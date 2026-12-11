#!/usr/bin/env python3
"""
GUI for the acoustic shutter speed tester (Tkinter + matplotlib).

    python shutter_gui.py

Pick the input, type a speed, press Arm (or Enter), fire the shutter.
Every shot is saved as a WAV and logged to shutter_log.csv in the output folder.
"""
import shutter_tester as st  # must come before sounddevice (enables ASIO)

import csv
import ctypes
import datetime
import json
import logging
import math
import queue
import re
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import numpy as np
import matplotlib
matplotlib.use("TkAgg")
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

__version__ = "1.1.0"

# Packaged builds keep settings, shots and the log next to the .exe.
HERE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
SETTINGS = HERE / "settings.json"
LOG = HERE / "shutter_gui.log"

logging.basicConfig(filename=LOG, level=logging.INFO, encoding="utf-8",
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("shutter")
sys.excepthook = lambda *e: log.critical("Unhandled error", exc_info=e)

AUTO = "auto"  # speed not known: measure, then guess the closest marked speed
SPEEDS = [AUTO, "8", "4", "2", "1", "1/2", "1/4", "1/8", "1/15", "1/30", "1/60",
          "1/125", "1/250", "1/500", "1/1000", "1/2000"]
RATES = ["44100", "48000", "88200", "96000", "176400", "192000"]
DETECTOR = [  # (field, label, tooltip-ish hint)
    ("trigger", "Trigger (dBFS)", "minimum level that starts a capture"),
    ("highpass", "High-pass (Hz)", "removes rumble and handling noise"),
    ("jump", "Jump (dB)", "level rise needed to count as a new click"),
    ("floor", "Floor (x noise)", "minimum level as a multiple of the noise floor"),
    ("rel", "Rel (x loudest)", "minimum level as a fraction of the loudest click"),
    ("holdoff", "Hold-off (ms)", "minimum time between clicks"),
]
VERDICT_COLORS = {"OK": "#2e9e4f", "MARGINAL": "#d18b00", "OFF": "#c8372d", None: "#777777"}


class Shot:
    def __init__(self, x, fs, speed, nominal, wav=None, stamp=None):
        self.x, self.fs, self.speed, self.nominal = x, fs, speed, nominal
        self.wav, self.stamp = wav, stamp or datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.res = None
        self.row = None  # history tree item id
        self.marks = [None, None]  # hand-placed start / end (seconds from start of recording)

    def manual(self):
        return None not in self.marks


class App:
    def __init__(self, root):
        self.root = root
        root.title(f"Shutter Speed Tester {__version__}")
        root.geometry("1180x780")
        root.minsize(900, 600)
        ttk.Style().theme_use("clam")

        self.uiq = queue.Queue()
        self.stop = None
        self.worker = None
        self.devices = []  # (index, label, max_in, api, name)
        self.shot = None
        self.shots = []

        root.report_callback_exception = self.on_tk_error
        log.info("---- started")
        self.cfg = self.load_settings()
        self.build()
        self.refresh_devices()
        self.root.after(50, self.poll)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------ settings

    def load_settings(self):
        d = vars(st.default_args())
        d.update(dict(device_name=None, out=str(HERE / "shots"), speed="1/60", rearm=False))
        try:
            d.update(json.loads(SETTINGS.read_text()))
        except (OSError, ValueError):
            pass
        return d

    def save_settings(self):
        d = dict(self.cfg)
        try:
            d.update(self.detector_values())
        except ValueError:
            pass
        d.update(channel=self.channel.get(), rate=self.rate.get(), out=self.out.get(),
                 speed=self.speed.get(), rearm=self.rearm.get(),
                 device_name=self.device_combo.get() or None)
        try:
            SETTINGS.write_text(json.dumps(d, indent=2))
        except OSError:
            pass

    # ------------------------------------------------------------ layout

    def build(self):
        root = self.root
        top = ttk.Frame(root, padding=(8, 8, 8, 0))
        top.pack(fill="x")

        # input
        inp = ttk.LabelFrame(top, text="Input", padding=6)
        inp.pack(side="left", fill="y")
        ttk.Label(inp, text="Device").grid(row=0, column=0, sticky="w")
        self.device_combo = ttk.Combobox(inp, state="readonly", width=46)
        self.device_combo.grid(row=0, column=1, columnspan=4, sticky="we", padx=4)
        self.device_combo.bind("<<ComboboxSelected>>", lambda e: self.on_device())
        ttk.Button(inp, text="↻", width=3, command=self.refresh_devices).grid(row=0, column=5)
        ttk.Label(inp, text="Channel").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.channel = tk.IntVar(value=self.cfg["channel"])
        self.channel_spin = ttk.Spinbox(inp, from_=0, to=63, width=5, textvariable=self.channel)
        self.channel_spin.grid(row=1, column=1, sticky="w", padx=4, pady=(4, 0))
        ttk.Label(inp, text="Rate").grid(row=1, column=2, sticky="e", pady=(4, 0))
        self.rate = tk.StringVar(value=str(self.cfg["rate"]))
        ttk.Combobox(inp, values=RATES, width=8, textvariable=self.rate).grid(
            row=1, column=3, sticky="w", padx=4, pady=(4, 0))
        ttk.Label(inp, text="Level").grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.meter = ttk.Progressbar(inp, maximum=60, length=220)
        self.meter.grid(row=2, column=1, columnspan=3, sticky="we", padx=4, pady=(4, 0))
        self.meter_lbl = ttk.Label(inp, text="", width=11)
        self.meter_lbl.grid(row=2, column=4, columnspan=2, sticky="w", pady=(4, 0))

        # shot
        sh = ttk.LabelFrame(top, text="Shot", padding=6)
        sh.pack(side="left", fill="y", padx=8)
        ttk.Label(sh, text="Speed").grid(row=0, column=0, sticky="w")
        self.speed = tk.StringVar(value=self.cfg["speed"])
        sp = ttk.Combobox(sh, values=SPEEDS, width=8, textvariable=self.speed)
        sp.grid(row=0, column=1, padx=4)
        ttk.Button(sh, text="◀", width=2, command=lambda: self.step_speed(-1)).grid(row=0, column=2)
        ttk.Button(sh, text="▶", width=2, command=lambda: self.step_speed(1)).grid(row=0, column=3)
        self.arm_btn = ttk.Button(sh, text="Arm  (Enter)", command=self.toggle_arm)
        self.arm_btn.grid(row=1, column=0, columnspan=4, sticky="we", pady=(6, 0))
        self.rearm = tk.BooleanVar(value=self.cfg["rearm"])
        ttk.Checkbutton(sh, text="Re-arm after each shot", variable=self.rearm).grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))

        # files
        fl = ttk.LabelFrame(top, text="Files", padding=6)
        fl.pack(side="left", fill="y")
        ttk.Button(fl, text="Open WAV…", command=self.open_wav).grid(row=0, column=0, sticky="we")
        ttk.Button(fl, text="Output folder…", command=self.pick_out).grid(row=1, column=0, sticky="we", pady=4)
        self.out = tk.StringVar(value=self.cfg["out"])
        ttk.Label(fl, textvariable=self.out, width=28, foreground="#555").grid(row=2, column=0, sticky="w")

        # status bar
        self.status = tk.StringVar(value="Ready.")
        ttk.Label(root, textvariable=self.status, relief="sunken", anchor="w", padding=(6, 2)).pack(
            side="bottom", fill="x")

        body = ttk.PanedWindow(root, orient="horizontal")
        body.pack(fill="both", expand=True, padx=8, pady=8)

        # left: plot + history
        left = ttk.PanedWindow(body, orient="vertical")
        body.add(left, weight=3)

        plot_frame = ttk.Frame(left)
        left.add(plot_frame, weight=3)
        self.fig = Figure(figsize=(7, 3.4), dpi=100)
        self.ax = self.fig.add_subplot(111)
        self.fig.subplots_adjust(left=0.07, right=0.99, top=0.95, bottom=0.14)
        self.canvas = FigureCanvasTkAgg(self.fig, master=plot_frame)
        tb = NavigationToolbar2Tk(self.canvas, plot_frame, pack_toolbar=False)
        tb.update()
        tb.pack(side="bottom", fill="x")
        self.toolbar = tb
        mk = ttk.Frame(plot_frame)
        mk.pack(side="bottom", fill="x")
        ttk.Label(mk, foreground="#555",
                  text="Measure by hand: left-click = start, right-click = end, drag a marker to move it. "
                       "Zoom with the toolbar, then turn zoom off to place markers.").pack(side="left", padx=4)
        ttk.Button(mk, text="Clear markers", command=self.clear_marks).pack(side="right")
        self.drag = None  # index of the marker being dragged
        self.canvas.mpl_connect("button_press_event", self.on_plot_press)
        self.canvas.mpl_connect("motion_notify_event", self.on_plot_motion)
        self.canvas.mpl_connect("button_release_event", self.on_plot_release)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.draw_empty()

        hist = ttk.LabelFrame(left, text="History (this session)", padding=4)
        left.add(hist, weight=2)
        cols = ("time", "nominal", "measured", "speed", "error", "verdict")
        self.hist = ttk.Treeview(hist, columns=cols, show="headings", height=6, selectmode="browse")
        for c, w in zip(cols, (110, 70, 140, 80, 80, 90)):
            self.hist.heading(c, text=c.capitalize())
            self.hist.column(c, width=w, anchor="center")
        for v, col in VERDICT_COLORS.items():
            if v:
                self.hist.tag_configure(v, foreground=col)
        hs = ttk.Scrollbar(hist, orient="vertical", command=self.hist.yview)
        self.hist.configure(yscrollcommand=hs.set)
        self.hist.pack(side="left", fill="both", expand=True)
        hs.pack(side="right", fill="y")
        self.hist.bind("<<TreeviewSelect>>", self.on_history_select)

        # right: result, clicks, detector
        right = ttk.Frame(body, padding=(8, 0, 0, 0))
        body.add(right, weight=1)

        res = ttk.LabelFrame(right, text="Result", padding=8)
        res.pack(fill="x")
        self.r_measured = ttk.Label(res, text="—", font=("Segoe UI", 20, "bold"))
        self.r_measured.pack(anchor="w")
        self.r_nominal = ttk.Label(res, text="", font=("Segoe UI", 10))
        self.r_nominal.pack(anchor="w")
        self.r_error = ttk.Label(res, text="", font=("Segoe UI", 10))
        self.r_error.pack(anchor="w")
        self.r_verdict = tk.Label(res, text="", font=("Segoe UI", 14, "bold"), fg="white",
                                  bg=VERDICT_COLORS[None], padx=10, pady=2)
        self.r_verdict.pack(anchor="w", pady=(4, 0))
        self.r_notes = ttk.Label(res, text="", foreground="#a05000", wraplength=300, justify="left")
        self.r_notes.pack(anchor="w", pady=(4, 0))

        cl = ttk.LabelFrame(right, text="Clicks  (select two to override)", padding=4)
        cl.pack(fill="both", expand=True, pady=8)
        self.clicks = ttk.Treeview(cl, columns=("n", "t", "db", "gap"), show="headings", height=6)
        for c, txt, w in (("n", "#", 30), ("t", "Time", 85), ("db", "Peak", 55), ("gap", "Gap to next", 130)):
            self.clicks.heading(c, text=txt)
            self.clicks.column(c, width=w, anchor="center")
        self.clicks.tag_configure("pair", background="#d6e9ff")
        self.clicks.pack(fill="both", expand=True)
        self.clicks.bind("<<TreeviewSelect>>", self.on_clicks_select)

        det = ttk.LabelFrame(right, text="Detector", padding=6)
        det.pack(fill="x")
        self.det_vars = {}
        for r, (key, label, hint) in enumerate(DETECTOR):
            ttk.Label(det, text=label).grid(row=r, column=0, sticky="w")
            v = tk.StringVar(value=f"{self.cfg[key]:g}")
            e = ttk.Entry(det, textvariable=v, width=9)
            e.grid(row=r, column=1, padx=4, pady=1)
            self.det_vars[key] = v
        bf = ttk.Frame(det)
        bf.grid(row=len(DETECTOR), column=0, columnspan=2, pady=(6, 0), sticky="we")
        ttk.Button(bf, text="Re-analyze", command=self.reanalyze).pack(side="left", expand=True, fill="x")
        ttk.Button(bf, text="Defaults", command=self.detector_defaults).pack(side="left", padx=(4, 0))

        root.bind("<Return>", lambda e: self.toggle_arm())
        root.bind("<Escape>", lambda e: self.cancel())

    # ------------------------------------------------------------ devices

    def refresh_devices(self):
        if self.worker and self.worker.is_alive():
            return  # don't restart PortAudio under an open stream
        try:
            import sounddevice as sd
            sd._terminate()
            sd._initialize()
            apis = sd.query_hostapis()
            self.devices = []
            for i, d in enumerate(sd.query_devices()):
                if d["max_input_channels"] > 0:
                    api = apis[d["hostapi"]]["name"]
                    self.devices.append((i, f"{i}: [{api}] {d['name']}", d["max_input_channels"], api, d["name"]))
            log.info("Input devices: %s", "; ".join(d[1] for d in self.devices))
        except Exception as e:  # no PortAudio, etc.
            log.exception("Device listing failed")
            self.devices = []
            self.status.set(f"Couldn't list audio devices: {e}")
        labels = [d[1] for d in self.devices]
        self.device_combo["values"] = labels
        want = self.device_combo.get() or self.cfg.get("device_name")
        # match by label, then by "[api] name" ignoring the index (indices can shift)
        pick = None
        if want in labels:
            pick = labels.index(want)
        elif want:
            tail = want.split(": ", 1)[-1]
            pick = next((k for k, l in enumerate(labels) if l.split(": ", 1)[-1] == tail), None)
        if pick is None and labels:
            pick = next((k for k, d in enumerate(self.devices) if "ASIO" in d[3]), 0)
        if pick is not None:
            self.device_combo.current(pick)
            self.on_device()

    def current_device(self):
        k = self.device_combo.current()
        return self.devices[k] if 0 <= k < len(self.devices) else None

    def on_device(self):
        d = self.current_device()
        if d:
            self.channel_spin.configure(to=d[2] - 1)
            if self.channel.get() > d[2] - 1:
                self.channel.set(0)

    # ------------------------------------------------------------ helpers

    def detector_values(self):
        out = {}
        for key, label, _ in DETECTOR:
            try:
                out[key] = float(self.det_vars[key].get())
            except ValueError:
                raise ValueError(f"{label}: not a number")
        return out

    def make_args(self):
        d = self.current_device()
        a = st.default_args(**self.detector_values())
        a.device = d[0] if d else None
        a.channel = int(self.channel.get())
        a.rate = int(self.rate.get())
        return a

    def detector_defaults(self):
        dflt = st.default_args()
        for key, _, _ in DETECTOR:
            self.det_vars[key].set(f"{getattr(dflt, key):g}")
        self.reanalyze()

    def parse_speed_box(self):
        s = self.speed.get().strip()
        if s.lower() in ("", "?", AUTO):
            return AUTO, None
        return s, st.parse_speed(s)

    def step_speed(self, step):
        s = self.speed.get().strip()
        k = SPEEDS.index(s) if s in SPEEDS else SPEEDS.index("1/60")
        k = min(max(1, k + step), len(SPEEDS) - 1)
        self.speed.set(SPEEDS[k])

    def pick_out(self):
        d = filedialog.askdirectory(initialdir=self.out.get())
        if d:
            self.out.set(d)

    # ------------------------------------------------------------ capture

    def toggle_arm(self):
        if self.worker and self.worker.is_alive():
            self.cancel()
        else:
            self.arm()

    def arm(self):
        if self.worker and self.worker.is_alive():
            return
        try:
            speed, nominal = self.parse_speed_box()
        except (ValueError, ZeroDivisionError):
            messagebox.showerror("Speed", f"Couldn't read the speed '{self.speed.get()}'.")
            return
        try:
            args = self.make_args()
        except ValueError as e:
            messagebox.showerror("Settings", str(e))
            return
        if args.device is None:
            messagebox.showerror("Input", "Pick an input device first.")
            return

        self.stop = threading.Event()
        stop = self.stop
        self.arm_btn.configure(text="Cancel  (Esc)")
        self.status.set("Measuring room noise…")

        def run():
            import sounddevice as sd
            # ASIO drivers are COM objects: a thread that opens one must initialize COM
            # first, or PortAudio fails with "Failed to load ASIO driver".
            com = sys.platform == "win32" and ctypes.windll.ole32.CoInitializeEx(None, 2) in (0, 1)
            log.info("Arming: device %s, channel %s, %s Hz, speed %s", args.device, args.channel,
                     args.rate, speed)
            try:
                x = st.capture(sd, args, args.rate, st.capture_window(nominal), stop=stop,
                               on_armed=lambda db: self.uiq.put(("armed", db)),
                               on_level=lambda db: self.uiq.put(("level", db)))
                self.uiq.put(("shot", Shot(x, args.rate, speed, nominal)))
            except st.Cancelled:
                log.info("Cancelled")
                self.uiq.put(("cancelled", None))
            except Exception as e:
                log.exception("Capture failed")
                self.uiq.put(("error", str(e)))
            finally:
                if com:
                    ctypes.windll.ole32.CoUninitialize()

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def cancel(self):
        if self.stop:
            self.stop.set()

    def poll(self):
        level = None
        try:
            while True:
                kind, val = self.uiq.get_nowait()
                if kind == "level":
                    level = val
                elif kind == "armed":
                    log.info("Armed, trigger %.1f dBFS", val)
                    self.status.set(f"ARMED (trigger {val:.1f} dBFS) - fire the shutter.  Esc cancels.")
                elif kind == "shot":
                    self.idle()
                    self.on_shot(val)
                    if self.rearm.get():
                        self.arm()
                elif kind == "cancelled":
                    self.idle()
                    self.status.set("Cancelled.")
                elif kind == "error":
                    self.idle()
                    self.status.set(f"Error: {val}  (details in {LOG.name})")
                    messagebox.showerror("Audio error", val)
        except queue.Empty:
            pass
        if level is not None:
            self.meter["value"] = max(0.0, min(60.0, level + 60))
            self.meter_lbl.configure(text=f"{level:6.1f} dBFS")
        self.root.after(50, self.poll)

    def idle(self):
        self.arm_btn.configure(text="Arm  (Enter)")
        self.meter["value"] = 0
        self.meter_lbl.configure(text="")

    # ------------------------------------------------------------ shots

    def on_shot(self, shot):
        import soundfile as sf
        outdir = Path(self.out.get())
        outdir.mkdir(parents=True, exist_ok=True)
        tag = "unknown" if shot.nominal is None else shot.speed.replace("/", "-")
        shot.wav = outdir / f"shot_{shot.stamp}_{tag}.wav"
        sf.write(shot.wav, shot.x, shot.fs)

        self.analyze_shot(shot)
        self.add_history(shot)
        self.write_log(outdir / "shutter_log.csv", shot)
        self.status.set(f"Saved {shot.wav}")

    def analyze_shot(self, shot):
        try:
            args = st.default_args(**self.detector_values())
        except ValueError as e:
            messagebox.showerror("Detector", str(e))
            return
        shot.res = st.analyze(shot.x, shot.fs, shot.nominal, args)
        if shot.manual():  # hand-placed markers win over the detector
            shot.res = st.evaluate(shot.res["clicks"], None, shot.nominal, span=shot.marks)
        r = shot.res
        log.info("Analyzed %s: speed %s, %d clicks, pair %s, measured %s, stops %s, %s",
                 shot.wav, shot.speed, len(r["clicks"]), r["pair"],
                 f"{r['measured'] * 1000:.3f} ms" if r["measured"] else None,
                 f"{r['stops']:+.3f}" if r["stops"] is not None else None, r["verdict"])
        self.show(shot)

    def write_log(self, log, shot):
        r = shot.res
        new = not log.exists()
        with log.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "nominal", "nominal_ms", "measured_ms", "error_stops", "wav"])
            w.writerow([
                shot.stamp, shot.speed,
                f"{shot.nominal * 1000:.3f}" if shot.nominal else "",
                f"{r['measured'] * 1000:.3f}" if r and r["measured"] else "",
                f"{r['stops']:+.3f}" if r and r["stops"] is not None else "",
                str(shot.wav),
            ])

    def hist_values(self, shot):
        r = shot.res or {}
        m = r.get("measured")
        t = datetime.datetime.strptime(shot.stamp, "%Y%m%d_%H%M%S").strftime("%H:%M:%S") \
            if re.fullmatch(r"\d{8}_\d{6}", shot.stamp) else shot.stamp
        return (t, shot.speed,
                (st.fmt_ms(m) + (" (manual)" if r.get("span") else "")) if m else "—",
                st.fmt_speed(m) if m else "—",
                f"{r['stops']:+.2f}" if r.get("stops") is not None else "—",
                r.get("verdict") or ("no pair" if not m else f"≈ {r['guess'][0]}" if r.get("guess") else "—"))

    def add_history(self, shot):
        self.shots.append(shot)
        r = shot.res or {}
        shot.row = self.hist.insert("", 0, values=self.hist_values(shot), tags=(r.get("verdict") or "",))
        self._select_silently(shot.row)

    def update_history(self, shot):
        if shot.row:
            r = shot.res or {}
            self.hist.item(shot.row, values=self.hist_values(shot), tags=(r.get("verdict") or "",))

    def _select_silently(self, row):
        self._ignore_hist = True
        self.hist.selection_set(row)
        self.hist.see(row)
        self.root.after_idle(lambda: setattr(self, "_ignore_hist", False))

    def on_history_select(self, _e):
        if getattr(self, "_ignore_hist", False):
            return
        sel = self.hist.selection()
        shot = next((s for s in self.shots if s.row in sel), None)
        if shot and shot is not self.shot:
            self.speed.set(shot.speed)
            self.show(shot)

    def reanalyze(self):
        if not self.shot:
            return
        try:
            self.shot.speed, self.shot.nominal = self.parse_speed_box()
        except (ValueError, ZeroDivisionError):
            messagebox.showerror("Speed", f"Couldn't read the speed '{self.speed.get()}'.")
            return
        self.analyze_shot(self.shot)
        self.update_history(self.shot)

    def open_wav(self):
        import soundfile as sf
        path = filedialog.askopenfilename(
            initialdir=self.out.get(), filetypes=[("WAV files", "*.wav"), ("All files", "*.*")])
        if not path:
            return
        try:
            x, fs = sf.read(path, dtype="float32")
        except Exception as e:
            messagebox.showerror("Open WAV", str(e))
            return
        if x.ndim > 1:
            x = x[:, min(int(self.channel.get()), x.shape[1] - 1)]
        # pick up the speed from our own file names: shot_YYYYMMDD_HHMMSS_1-60.wav
        m = re.match(r"shot_(\d{8}_\d{6})_(.+)\.wav$", Path(path).name, re.I)
        stamp = Path(path).stem
        if m:
            stamp = m.group(1)
            self.speed.set(AUTO if m.group(2) == "unknown" else m.group(2).replace("-", "/"))
        try:
            speed, nominal = self.parse_speed_box()
        except (ValueError, ZeroDivisionError):
            speed, nominal = AUTO, None
        shot = Shot(x, fs, speed, nominal, wav=Path(path), stamp=stamp)
        self.analyze_shot(shot)
        self.add_history(shot)
        self.status.set(f"Loaded {path}  ({len(x) / fs:.2f} s @ {fs} Hz)")

    # ------------------------------------------------------------ display

    def show(self, shot, keep_view=False):
        self.shot = shot
        if shot.res is None:
            return
        self.show_result(shot)
        self.fill_clicks(shot)
        self.plot(shot, keep_view)

    def show_result(self, shot):
        r = shot.res
        m = r["measured"]
        if m:
            self.r_measured.configure(text=f"{st.fmt_ms(m)}   ({st.fmt_speed(m)})"
                                           + ("   manual" if r.get("span") else ""))
        else:
            self.r_measured.configure(text="no pair found")
        g = r.get("guess")
        guess_txt = f"Closest marked speed: {g[0]}  ({g[2]:+.2f} stops from it)" if g else ""
        if shot.nominal:
            self.r_nominal.configure(text=f"Set to: {st.fmt_ms(shot.nominal)}  ({st.fmt_speed(shot.nominal)})")
        else:
            self.r_nominal.configure(text="Speed not set (auto)")
        if r["stops"] is not None:
            err = f"Error: {r['stops']:+.2f} stops, {r['direction']}"
            # mention the guess too when it isn't the speed that was set
            if g and abs(math.log2(g[1] / shot.nominal)) > 0.1:
                err += "\n" + guess_txt
            self.r_error.configure(text=err)
        else:
            self.r_error.configure(text=guess_txt)
        if r["verdict"]:
            self.r_verdict.configure(text=r["verdict"], bg=VERDICT_COLORS[r["verdict"]])
        elif g:
            self.r_verdict.configure(text=f"≈ {g[0]}", bg="#3a5f9e")
        else:
            self.r_verdict.configure(text="—", bg=VERDICT_COLORS[None])
        self.r_notes.configure(text="\n".join(r["notes"]))

    def fill_clicks(self, shot):
        r = shot.res
        self._ignore_clicks = True
        self.clicks.delete(*self.clicks.get_children())
        t0 = r["clicks"][0][0] if r["clicks"] else 0
        pair = r["pair"] or ()
        cl = r["clicks"]
        for k, (t, db) in enumerate(cl):
            gap = ""
            if k + 1 < len(cl):
                d = cl[k + 1][0] - t
                gap = f"{st.fmt_ms(d)}  ~{st.nearest_marked(d)[0]}"
            self.clicks.insert("", "end", iid=str(k), values=(k + 1, "+" + st.fmt_ms(t - t0), f"{db:.1f}", gap),
                               tags=("pair",) if k in pair else ())
        self.root.after_idle(lambda: setattr(self, "_ignore_clicks", False))

    def on_clicks_select(self, _e):
        if getattr(self, "_ignore_clicks", False) or not self.shot or not self.shot.res:
            return
        sel = sorted(int(i) for i in self.clicks.selection())
        if len(sel) != 2:
            return
        self.shot.marks = [None, None]
        self.shot.res = st.evaluate(self.shot.res["clicks"], tuple(sel), self.shot.nominal)
        self.update_history(self.shot)
        self.show(self.shot)
        self.status.set(f"Using clicks #{sel[0] + 1} -> #{sel[1] + 1} (manual)")

    def draw_empty(self):
        self.ax.clear()
        self.ax.set_xlabel("time after trigger (ms)")
        self.ax.text(0.5, 0.5, "Arm and fire the shutter, or open a WAV", ha="center", va="center",
                     transform=self.ax.transAxes, color="#888")
        self.ax.set_yticks([])
        self.canvas.draw_idle()

    # ------------------------------------------------------------ hand-placed markers

    def _ms(self, t):
        return (t - st.PRE_TRIGGER) * 1000

    def _near_marker(self, event):
        """Index of the marker within a few pixels of the mouse, or None."""
        for k, t in enumerate(self.shot.marks):
            if t is not None:
                px = self.ax.transData.transform((self._ms(t), 0))[0]
                if abs(px - event.x) <= 6:
                    return k
        return None

    def _event_time(self, event):
        t = event.xdata / 1000 + st.PRE_TRIGGER
        return min(max(t, 0.0), len(self.shot.x) / self.shot.fs)

    def on_plot_press(self, event):
        if (not self.shot or self.shot.res is None or event.inaxes is not self.ax
                or self.toolbar.mode or event.button not in (1, 3)):
            return
        k = self._near_marker(event)
        if k is None:
            k = 0 if event.button == 1 else 1
            self.shot.marks[k] = self._event_time(event)
        self.drag = k
        self.apply_marks(final=False)

    def on_plot_motion(self, event):
        if self.drag is None or event.inaxes is not self.ax or event.xdata is None:
            return
        self.shot.marks[self.drag] = self._event_time(event)
        self.apply_marks(final=False)

    def on_plot_release(self, _event):
        if self.drag is None:
            return
        self.drag = None
        self.apply_marks(final=True)

    def apply_marks(self, final):
        shot = self.shot
        if shot.manual():
            shot.res = st.evaluate(shot.res["clicks"], None, shot.nominal, span=shot.marks)
            self.show_result(shot)
            self.fill_clicks(shot)
        self.plot(shot, keep_view=True)
        if not final:
            return
        if shot.manual():
            self.update_history(shot)
            r = shot.res
            log.info("Manual markers on %s: %.3f ms, stops %s", shot.wav, r["measured"] * 1000,
                     f"{r['stops']:+.3f}" if r["stops"] is not None else None)
            self.status.set(f"Measured by hand: {st.fmt_ms(r['measured'])}. "
                            "Drag the markers to adjust, or Clear markers to go back to automatic.")
        else:
            self.status.set("Start marker placed. Right-click to place the end marker.")

    def clear_marks(self):
        if not self.shot or self.shot.res is None:
            return
        self.shot.marks = [None, None]
        self.reanalyze_keep_view()
        self.status.set("Markers cleared: back to automatic click detection.")

    def reanalyze_keep_view(self):
        view = (self.ax.get_xlim(), self.ax.get_ylim())
        self.analyze_shot(self.shot)
        self.update_history(self.shot)
        self.ax.set_xlim(view[0]); self.ax.set_ylim(view[1])
        self.canvas.draw_idle()

    def plot(self, shot, keep_view=False):
        ax = self.ax
        view = (ax.get_xlim(), ax.get_ylim()) if keep_view else None
        ax.clear()
        x, fs, r = shot.x, shot.fs, shot.res
        t_ms = (np.arange(len(x)) / fs - st.PRE_TRIGGER) * 1000
        # min/max decimation keeps long captures fast to draw
        n = len(x)
        step = max(1, n // 4000)
        if step > 1:
            m = n // step
            xr = x[: m * step].reshape(m, step)
            tt = np.repeat(t_ms[: m * step : step], 2)
            yy = np.column_stack([xr.min(1), xr.max(1)]).ravel()
            ax.plot(tt, yy, lw=0.6, color="#3a5f9e")
        else:
            ax.plot(t_ms, x, lw=0.6, color="#3a5f9e")

        pair = r["pair"]
        if pair:
            a = (r["clicks"][pair[0]][0] - st.PRE_TRIGGER) * 1000
            b = (r["clicks"][pair[1]][0] - st.PRE_TRIGGER) * 1000
            ax.axvspan(min(a, b), max(a, b), color=VERDICT_COLORS.get(r["verdict"], "#777"), alpha=0.15)
        top = float(np.abs(x).max()) or 1.0
        for k, (t, _db) in enumerate(r["clicks"]):
            tm = (t - st.PRE_TRIGGER) * 1000
            on = pair and k in pair
            ax.axvline(tm, color="#c8372d" if on else "#999", lw=1.2 if on else 0.8, ls="-" if on else "--")
            ax.text(tm, top * 1.02, f"#{k + 1}", ha="center", va="bottom", fontsize=8,
                    color="#c8372d" if on else "#666")
        # hand-placed markers
        if r.get("span"):
            a, b = (self._ms(t) for t in r["span"])
            ax.axvspan(a, b, color=VERDICT_COLORS.get(r["verdict"]) or "#3a5f9e", alpha=0.18)
        for k, t in enumerate(shot.marks):
            if t is not None:
                ax.axvline(self._ms(t), color="#e07b00", lw=1.6)
                ax.text(self._ms(t), -top * 1.08, "start" if k == 0 else "end", ha="center",
                        va="bottom", fontsize=8, color="#e07b00", fontweight="bold")
        if view:
            ax.set_xlim(view[0]); ax.set_ylim(view[1])
        else:
            ax.set_ylim(-top * 1.12, top * 1.12)
            ax.set_xlim(t_ms[0], t_ms[-1])
        ax.set_xlabel("time after trigger (ms)")
        ax.set_yticks([])
        title = f"{shot.wav.name if shot.wav else ''}"
        ax.set_title(title, fontsize=9, loc="left", color="#555")
        self.canvas.draw_idle()

    # ------------------------------------------------------------ close

    def on_tk_error(self, *exc):
        log.error("GUI error", exc_info=exc)
        self.status.set(f"Error: {exc[1]}  (details in {LOG.name})")

    def on_close(self):
        self.cancel()
        self.save_settings()
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
