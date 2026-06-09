"""
Manual reel variant generation tab.

This is a UI wrapper around media.video_variants.make_account_variant().
It lets the operator choose one source reel and generate an arbitrary number
of output files now; automatic posting can call the same media helper later.
"""
from __future__ import annotations

import os
import threading
from datetime import datetime
from tkinter import filedialog, messagebox

import customtkinter as ctk

from media.video_variants import make_account_variant
from ui import theme as T
from ui.widgets import Card, IconButton, IntEntry, PageHeader


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_OUTPUT_DIR = os.path.join(ROOT, "content", "reel_variants")


class _TabLogger:
    """Tiny logger adapter for make_account_variant(log=...)."""

    def __init__(self, emit):
        self._emit = emit

    def info(self, message: str):
        self._emit(message)


class VariantGeneratorTab(ctk.CTkFrame):
    def __init__(self, parent):
        super().__init__(parent, fg_color=T.BG_PANEL)
        self._source_path = ctk.StringVar(value="")
        self._output_dir = ctk.StringVar(value=DEFAULT_OUTPUT_DIR)
        self._allow_hflip = ctk.BooleanVar(value=False)
        self._running = False
        self._last_outputs: list[str] = []
        self._build()

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        header = PageHeader(
            self,
            "Variant Generator",
            "Choose one reel and generate manual per-run video variations.",
        )
        header.grid(
            row=0, column=0, sticky="ew",
            padx=T.PAD_MD, pady=(T.PAD_MD, T.PAD_SM),
        )

        controls = Card(self, title="Source and output")
        controls.grid(row=1, column=0, sticky="ew", padx=T.PAD_MD, pady=T.PAD_SM)
        controls.body.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            controls.body,
            text="Reel file",
            text_color=T.FG_SECONDARY,
            font=T.FONT_LABEL,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=(0, T.PAD_SM), pady=T.PAD_XS)

        self._source_entry = ctk.CTkEntry(
            controls.body,
            textvariable=self._source_path,
            fg_color=T.BG_INPUT,
            border_color=T.BORDER,
            text_color=T.FG_PRIMARY,
            placeholder_text="Choose an .mp4, .mov, or .webm reel",
        )
        self._source_entry.grid(row=0, column=1, sticky="ew", pady=T.PAD_XS)

        IconButton(
            controls.body,
            text="Browse",
            width=90,
            command=self._pick_source,
        ).grid(row=0, column=2, padx=(T.PAD_SM, 0), pady=T.PAD_XS)

        ctk.CTkLabel(
            controls.body,
            text="Output folder",
            text_color=T.FG_SECONDARY,
            font=T.FONT_LABEL,
            anchor="w",
        ).grid(row=1, column=0, sticky="w", padx=(0, T.PAD_SM), pady=T.PAD_XS)

        self._output_entry = ctk.CTkEntry(
            controls.body,
            textvariable=self._output_dir,
            fg_color=T.BG_INPUT,
            border_color=T.BORDER,
            text_color=T.FG_PRIMARY,
        )
        self._output_entry.grid(row=1, column=1, sticky="ew", pady=T.PAD_XS)

        IconButton(
            controls.body,
            text="Browse",
            width=90,
            command=self._pick_output_dir,
        ).grid(row=1, column=2, padx=(T.PAD_SM, 0), pady=T.PAD_XS)

        options = Card(self, title="Generation")
        options.grid(row=2, column=0, sticky="nsew", padx=T.PAD_MD, pady=T.PAD_SM)
        options.body.grid_columnconfigure(0, weight=0)
        options.body.grid_columnconfigure(1, weight=1)
        options.body.grid_rowconfigure(3, weight=1)

        row = ctk.CTkFrame(options.body, fg_color="transparent")
        row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, T.PAD_SM))

        self._count = IntEntry(row, "Variations", "5", width=100)
        self._count.pack(side="left", padx=(0, T.PAD_MD))

        ctk.CTkSwitch(
            row,
            text="Allow horizontal flip",
            variable=self._allow_hflip,
            text_color=T.FG_SECONDARY,
            font=T.FONT_BODY,
            progress_color=T.ACCENT,
        ).pack(side="left", padx=T.PAD_SM)

        self._generate_btn = IconButton(
            row,
            text="Generate Variants",
            width=170,
            variant="accent",
            command=self._start_generation,
        )
        self._generate_btn.pack(side="right")

        self._status_lbl = ctk.CTkLabel(
            options.body,
            text="Ready",
            text_color=T.FG_SECONDARY,
            font=T.FONT_LABEL,
            anchor="w",
        )
        self._status_lbl.grid(row=1, column=0, columnspan=2, sticky="ew")

        self._progress = ctk.CTkProgressBar(
            options.body,
            height=10,
            progress_color=T.ACCENT,
            fg_color=T.BG_INPUT,
        )
        self._progress.grid(row=2, column=0, columnspan=2, sticky="ew", pady=T.PAD_SM)
        self._progress.set(0)

        self._log = ctk.CTkTextbox(
            options.body,
            font=T.FONT_MONO,
            wrap="none",
            border_width=1,
            border_color=T.BORDER,
            fg_color=T.BG_INPUT,
            text_color=T.FG_PRIMARY,
        )
        self._log.grid(row=3, column=0, columnspan=2, sticky="nsew")
        self._append_log("Generated file paths will appear here.")

    # ------------------------------------------------------------------
    # File pickers
    # ------------------------------------------------------------------

    def _pick_source(self):
        path = filedialog.askopenfilename(
            title="Choose source reel",
            initialdir=os.path.join(ROOT, "content"),
            filetypes=[
                ("Video files", "*.mp4 *.mov *.m4v *.webm"),
                ("All files", "*.*"),
            ],
        )
        if path:
            self._source_path.set(path)

    def _pick_output_dir(self):
        path = filedialog.askdirectory(
            title="Choose output folder",
            initialdir=self._output_dir.get() or DEFAULT_OUTPUT_DIR,
        )
        if path:
            self._output_dir.set(path)

    # ------------------------------------------------------------------
    # Generation
    # ------------------------------------------------------------------

    def _start_generation(self):
        if self._running:
            return

        source = self._source_path.get().strip()
        out_dir = self._output_dir.get().strip() or DEFAULT_OUTPUT_DIR
        count = self._count.get()

        if not source:
            messagebox.showwarning("No reel selected", "Choose a source reel first.")
            return
        if not os.path.isfile(source):
            messagebox.showwarning("Missing reel", "The selected reel file was not found.")
            return
        if count <= 0:
            messagebox.showwarning("Invalid count", "Enter at least 1 variation.")
            return

        os.makedirs(out_dir, exist_ok=True)
        self._running = True
        self._last_outputs = []
        self._progress.set(0)
        self._clear_log()
        self._set_status(f"Generating {count} variation(s)...", T.FG_SECONDARY)
        self._generate_btn.configure(state="disabled", text="Generating...")

        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        allow_hflip = bool(self._allow_hflip.get())

        def worker():
            logger = _TabLogger(lambda msg: self.after(0, lambda m=msg: self._append_log(m)))
            outputs = []
            try:
                for idx in range(1, count + 1):
                    label = f"manual-{run_id}-{idx:03d}"
                    self.after(
                        0,
                        lambda i=idx: self._set_status(
                            f"Encoding variation {i} of {count}...", T.FG_SECONDARY
                        ),
                    )
                    path = make_account_variant(
                        source,
                        label,
                        out_dir=out_dir,
                        allow_hflip=allow_hflip,
                        force=False,
                        log=logger,
                    )
                    outputs.append(path)
                    self.after(
                        0,
                        lambda p=path, i=idx: self._record_output(p, i, count),
                    )
                self.after(0, lambda: self._finish_success(outputs))
            except Exception as exc:
                self.after(0, lambda e=exc: self._finish_error(str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _record_output(self, path: str, index: int, total: int):
        self._last_outputs.append(path)
        self._progress.set(index / max(total, 1))
        self._append_log(path)

    def _finish_success(self, outputs: list[str]):
        self._running = False
        self._generate_btn.configure(state="normal", text="Generate Variants")
        self._progress.set(1)
        self._set_status(
            f"Done: generated {len(outputs)} variation(s) in {self._output_dir.get()}",
            T.STATUS_ACTIVE,
        )

    def _finish_error(self, message: str):
        self._running = False
        self._generate_btn.configure(state="normal", text="Generate Variants")
        self._set_status(f"Error: {message[:160]}", T.STATUS_ERROR)
        self._append_log("")
        self._append_log(f"ERROR: {message}")

    # ------------------------------------------------------------------
    # UI helpers
    # ------------------------------------------------------------------

    def _set_status(self, text: str, color: str):
        self._status_lbl.configure(text=text, text_color=color)

    def _clear_log(self):
        self._log.delete("1.0", "end")

    def _append_log(self, text: str):
        self._log.insert("end", f"{text}\n")
        self._log.see("end")
