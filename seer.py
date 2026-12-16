#!/usr/bin/env python3
"""seer - live screen describer for blind and low-vision gamers.

Watches a screen region (a game window or an OBS preview of a console
capture) and speaks plain spatial descriptions through the local Windows
voice. Frames go to a fast vision model; narration is offline TTS.
Extras: floating high-contrast filter window, on-screen subtitles,
voice picker, volume ducking, region picker, hold-hotkey rapid mode,
repeat-last hotkey, game profiles. See README.txt.
"""

import base64
import io
import json
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import scrolledtext, ttk, simpledialog
import urllib.error
import urllib.request

import mss
import pyttsx3
import requests
from PIL import Image, ImageChops, ImageFilter, ImageOps

API_URL = "https://api.groq.com/openai/v1/chat/completions"

ELEMENTS = [
    ("surroundings", "surroundings"),
    ("glass", "glass"),
    ("paths", "paths/doors"),
    ("hazards", "hazards"),
    ("items", "items"),
    ("text", "text"),
]


def build_prompt(enabled):
    parts = []
    if enabled.get("surroundings", True):
        parts.append("immediate surroundings, surfaces and terrain")
    if enabled.get("glass", True):
        parts.append("glass, water and other see-through or reflective "
                     "surfaces, and what can be seen through them")
    if enabled.get("paths", True):
        parts.append("openings, doors and paths, and where they lead")
    if enabled.get("hazards", True):
        parts.append("hazards, creatures and enemies, with direction "
                     "(ahead, left, right, behind)")
    if enabled.get("items", False):
        parts.append("items, pickups and interactive objects")
    if enabled.get("text", False):
        parts.append("any readable on-screen text")
    if not parts:
        parts.append("the most important thing happening")
    return (
        "You are a live narrator for a blind gamer playing on a console "
        "captured through a video feed. Describe this single game frame "
        "for someone who cannot see it, in 2-3 short spoken sentences. "
        "Cover: " + "; ".join(parts) + ". Be spatial and plain. "
        "No preamble, no hedging."
    )


BRAINS = [
    ("groq: qwen3.8-27b (free)", "groq"),
    ("cloudflare: llama-3.2-11b-vision (free)", "cf_llama"),
]
CF_MODELS = {
    "cf_llama": "@cf/meta/llama-3.2-11b-vision-instruct",
}


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


DEFAULT_ELEMENTS = {"surroundings": True, "glass": True, "paths": True,
                    "hazards": True, "items": False, "text": False}


class Settings:
    def __init__(self):
        self.path = os.path.join(app_dir(), "settings.json")
        self.data = {
            "api_key": "",
            "model": "qwen/qwen3.8-27b",
            "interval_seconds": 2.5,
            "region": None,
            "speak": True,
            "only_on_change": True,
            "filter_on": True,
            "subtitles": True,
            "voice_id": "",
            "rate": 195,
            "duck_volume": True,
            "duck_level": 30,
            "hotkey": "`",
            "repeat_hotkey": "ctrl+`",
            "brain": "groq",
            "cf_account_id": "",
            "cf_api_key": "",
            "profiles": {},
            "elements": dict(DEFAULT_ELEMENTS),
        }
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                for k, v in saved.items():
                    if k == "elements":
                        self.data["elements"].update(v)
                    else:
                        self.data[k] = v
            except Exception:
                pass

    def save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2)
        except Exception:
            pass


class Duck:
    """Dips the Windows master volume while seer speaks. Best effort."""

    def __init__(self, level_pct):
        self.level = max(1, min(100, int(level_pct))) / 100.0
        self.vol = None

    def _iface(self):
        if self.vol is not None:
            return self.vol
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        dev = AudioUtilities.GetSpeakers()
        iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        self.vol = iface.QueryInterface(IAudioEndpointVolume)
        return self.vol

    def duck(self):
        try:
            v = self._iface()
            self.saved = v.GetMasterVolumeLevelScalar()
            v.SetMasterVolumeLevelScalar(self.level, None)
            return True
        except Exception:
            return False

    def restore(self):
        try:
            v = self._iface()
            v.SetMasterVolumeLevelScalar(getattr(self, "saved", None) or 0.5,
                                         None)
        except Exception:
            pass


class TtsWorker(threading.Thread):
    """Speaks queued lines through SAPI. New lines cut off the current one."""

    def __init__(self, settings):
        super().__init__(daemon=True)
        self.settings = settings
        self.q = []
        self.cv = threading.Condition()
        self.alive = True

    def say(self, text):
        with self.cv:
            self.q = [text]
            self.cv.notify()

    def stop_current(self):
        try:
            self.engine.stop()
        except Exception:
            pass

    def run(self):
        self.engine = pyttsx3.init()
        self.engine.setProperty("rate", 195)
        while self.alive:
            with self.cv:
                while self.alive and not self.q:
                    self.cv.wait()
                if not self.alive:
                    return
                text = self.q.pop(0)
            duck = None
            if self.settings.data.get("duck_volume", False):
                duck = Duck(self.settings.data.get("duck_level", 30))
                if not duck.duck():
                    duck = None
            try:
                vid = self.settings.data.get("voice_id", "")
                if vid:
                    self.engine.setProperty("voice", vid)
                self.engine.setProperty(
                    "rate", int(self.settings.data.get("rate", 195)))
                self.engine.stop()
                self.engine.say(text)
                self.engine.runAndWait()
            except Exception:
                pass
            finally:
                if duck:
                    duck.restore()


class CaptureWorker(threading.Thread):
    """Grabs frames, filters them, and asks the vision model.
    One request in flight at a time; identical frames are skipped."""

    def __init__(self, settings, on_text, on_status, on_frame, force_flag):
        super().__init__(daemon=True)
        self.settings = settings
        self.on_text = on_text
        self.on_status = on_status
        self.on_frame = on_frame
        self.force_flag = force_flag
        self.running = False
        self.wake = threading.Event()
        self.last_thumb = None

    def grab(self):
        width = int(self.settings.data.get("image_width", 1280))
        region = self.settings.data.get("region")
        with mss.mss() as sct:
            if region:
                mon = {"left": int(region[0]), "top": int(region[1]),
                       "width": int(region[2]), "height": int(region[3])}
            else:
                mon = sct.monitors[1]
            shot = sct.grab(mon)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        if img.width > width:
            img = img.resize((width, int(img.height * width / img.width)),
                             Image.LANCZOS)
        return img

    def scene_changed(self, img):
        thumb = img.convert("L").resize((64, 36))
        last = self.last_thumb
        self.last_thumb = thumb
        if last is None:
            return True
        diff = ImageChops.difference(thumb, last)
        total = 0
        for v in diff.getdata():
            total += v
        return (total / (64 * 36)) >= 6.0

    def make_filtered(self, img):
        small = img.resize((480, int(img.height * 480 / img.width)),
                           Image.LANCZOS)
        base = ImageOps.autocontrast(small.convert("L"), cutoff=2)
        edges = small.convert("L").filter(ImageFilter.FIND_EDGES)
        edges = edges.point(lambda p: min(255, int(p * 1.6)))
        return Image.merge("RGB", (base, base, edges))

    def brain(self):
        key = self.settings.data.get("brain", "groq")
        if key in CF_MODELS:
            url = ("https://api.cloudflare.com/client/v4/"
                   + str(self.settings.data.get("cf_account_id", ""))
                   + "/ai/v1/chat/completions")
            return (url, self.settings.data.get("cf_api_key", ""),
                    CF_MODELS[key])
        return (API_URL, self.settings.data.get("api_key", ""),
                self.settings.data.get("model", "qwen/qwen3.8-27b"))

    def describe(self, jpeg, prompt):
        b64 = base64.b64encode(jpeg).decode("ascii")
        url, api_key, model = self.brain()
        payload = {
            "model": model,
            "temperature": 0.4,
            "max_tokens": 300,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": "data:image/jpeg;base64," + b64}},
                ],
            }],
        }
        headers = {
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
        }
        r = requests.post(url, json=payload, headers=headers, timeout=30)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip()

    def current_interval(self):
        try:
            import keyboard
            held = keyboard.is_pressed(
                str(self.settings.data.get("hotkey", "`")))
        except Exception:
            held = False
        locked = bool(getattr(getattr(self, "app", None), "rapid_lock", False))
        return 1.0 if (held or locked) else float(
            self.settings.data.get("interval_seconds", 2.5))

    def run(self):
        self.running = True
        prompt = build_prompt(self.settings.data.get("elements", {}))
        while self.running:
            started = time.time()
            force = self.force_flag.is_set()
            self.force_flag.clear()
            try:
                img = self.grab()
                try:
                    self.on_frame(self.make_filtered(img))
                except Exception:
                    pass
                changed = self.scene_changed(img)
                if force or changed or not self.settings.data.get(
                        "only_on_change", True):
                    buf = io.BytesIO()
                    img.save(buf, "JPEG", quality=70)
                    self.on_status("describing...")
                    text = self.describe(buf.getvalue(), prompt)
                    if text:
                        self.on_text(text)
                        self.on_status("speaking")
                else:
                    self.on_status("watching (no change)")
            except urllib.error.HTTPError as e:
                try:
                    msg = e.read().decode("utf-8", "ignore")[:200]
                except Exception:
                    msg = str(e)
                self.on_status("api error " + str(e.code) + " " + msg)
            except Exception as e:
                self.on_status("error: " + str(e)[:200])
            pause = max(0.5, self.current_interval() - (time.time() - started))
            self.wake.wait(pause)
        self.on_status("stopped")


class SeerApp:
    def __init__(self, root):
        self.root = root
        root.title("seer")
        self.settings = Settings()
        self.tts = TtsWorker(self.settings)
        self.tts.start()
        self.worker = None
        self.force_flag = threading.Event()
        self.photo = None
        self.filter_win = None
        self.sub_win = None
        self.last_text = ""
        self.rapid_lock = False
        self._last_tap = 0.0

        outer = ttk.Frame(root, padding=12)
        outer.grid(sticky="nsew")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(3, weight=1)

        top = ttk.Frame(outer)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.start_btn = ttk.Button(top, text="Start describing",
                                    command=self.toggle, width=18)
        self.start_btn.grid(row=0, column=0, sticky="w")
        ttk.Button(top, text="Describe now", width=13,
                   command=self.describe_now).grid(row=0, column=1,
                                                   padx=(8, 0))
        ttk.Button(top, text="Pick region", width=12,
                   command=self.pick_region).grid(row=0, column=2,
                                                  padx=(8, 0))
        ttk.Label(top, text="every (sec)").grid(row=0, column=3, padx=(16, 4))
        self.interval = tk.StringVar(
            value=str(self.settings.data.get("interval_seconds", 2.5)))
        ttk.Spinbox(top, from_=1, to=10, increment=0.5,
                    textvariable=self.interval, width=5).grid(row=0,
                                                              column=4)
        self.status = tk.StringVar(value="starting...")
        ttk.Label(top, textvariable=self.status).grid(
            row=0, column=5, sticky="w", padx=(16, 0))

        # element toggles
        tog = ttk.Frame(outer)
        tog.grid(row=1, column=0, sticky="w", pady=(8, 2))
        self.element_vars = {}
        for i, (key, label) in enumerate(ELEMENTS):
            var = tk.BooleanVar(
                value=bool(self.settings.data["elements"].get(key, False)))
            self.element_vars[key] = var
            ttk.Checkbutton(tog, text=label, variable=var).grid(
                row=0, column=i, padx=(0, 10), sticky="w")

        # voice + rate + options
        opts = ttk.Frame(outer)
        opts.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 4))
        ttk.Label(opts, text="voice").grid(row=0, column=0, padx=(0, 4))
        self.voice_box = ttk.Combobox(opts, width=28, state="readonly")
        self.voice_box.grid(row=0, column=1, padx=(0, 10))
        try:
            names = []
            for v in pyttsx3.init().getProperty("voices"):
                names.append(v.name)
            self.voice_box["values"] = names or ["(default)"]
            self.voice_map = {v.name: v.id for v in
                              pyttsx3.init().getProperty("voices")}
        except Exception:
            self.voice_map = {}
            self.voice_box["values"] = ["(default)"]
        saved_voice = self.settings.data.get("voice_id", "")
        for name, vid in self.voice_map.items():
            if vid == saved_voice:
                self.voice_box.set(name)
        if not self.voice_box.get():
            self.voice_box.set("(default)" if self.voice_box["values"]
                               and self.voice_box["values"][0] == "(default)"
                               else "")
        ttk.Label(opts, text="speed").grid(row=0, column=2, padx=(0, 4))
        self.rate = tk.IntVar(value=int(self.settings.data.get("rate", 195)))
        ttk.Scale(opts, from_=100, to=400, variable=self.rate,
                  length=120).grid(row=0, column=3, padx=(0, 4))
        ttk.Label(opts, textvariable=self.rate).grid(row=0, column=4)
        self.sub_var = tk.BooleanVar(
            value=bool(self.settings.data.get("subtitles", True)))
        ttk.Checkbutton(opts, text="subtitles", variable=self.sub_var,
                        command=self.sync_subtitles).grid(row=0, column=5,
                                                          padx=(14, 0))
        self.duck_var = tk.BooleanVar(
            value=bool(self.settings.data.get("duck_volume", True)))
        ttk.Checkbutton(opts, text="duck game volume", variable=self.duck_var
                        ).grid(row=0, column=6, padx=(10, 0))

        # profiles
        prof = ttk.Frame(outer)
        prof.grid(row=3, column=0, sticky="ew", pady=(2, 4))
        ttk.Label(prof, text="profile").grid(row=0, column=0, padx=(0, 4))
        self.profile_box = ttk.Combobox(prof, width=18, state="readonly",
                                        values=list(
                                            self.settings.data.get(
                                                "profiles", {}).keys()))
        self.profile_box.grid(row=0, column=1, padx=(0, 6))
        self.profile_box.bind("<<ComboboxSelected>>", self.load_profile)
        ttk.Button(prof, text="save profile", width=12,
                   command=self.save_profile).grid(row=0, column=2)
        ttk.Label(prof, text="brain").grid(row=0, column=3, padx=(18, 4))
        self.brain_box = ttk.Combobox(prof, width=36, state="readonly",
                                      values=[b[0] for b in BRAINS])
        self.brain_box.grid(row=0, column=4)
        saved_brain = self.settings.data.get("brain", "groq")
        for label, key in BRAINS:
            if key == saved_brain:
                self.brain_box.set(label)
        if not self.brain_box.get():
            self.brain_box.set(BRAINS[0][0])

        self.log = scrolledtext.ScrolledText(outer, width=64, height=10,
                                             wrap="word")
        self.log.grid(row=4, column=0, columnspan=2, sticky="nsew")

        self.start_hotkeys()
        self.sync_subtitles()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # --- hotkeys ---
    def start_hotkeys(self):
        try:
            import keyboard
            key = str(self.settings.data.get("hotkey", "`"))
            rkey = str(self.settings.data.get("repeat_hotkey", "ctrl+`"))

            def on_tap():
                now = time.monotonic()
                if now - self._last_tap < 0.35:
                    self._last_tap = 0.0

                    def lock_rapid():
                        self.rapid_lock = True
                        if not (self.worker and self.worker.running):
                            self.toggle()
                        self.set_status(
                            "rapid locked on - describing every second."
                            " single tap stops.")

                    self.root.after(0, lock_rapid)
                else:
                    self._last_tap = now
                    self.root.after(0, self.toggle)

            keyboard.add_hotkey(key, on_tap)
            keyboard.add_hotkey(
                rkey, lambda: self.root.after(0, self.repeat_last))
            self.set_status("ready - " + key + " starts, double-tap " + key +
                            " locks rapid, " + rkey + " repeats last")
        except Exception:
            self.set_status("ready (button only, hotkeys unavailable)")

    def repeat_last(self):
        if self.last_text:
            self.tts.say(self.last_text)

    # --- subtitles ---
    def sync_subtitles(self):
        want = bool(self.sub_var.get())
        self.settings.data["subtitles"] = want
        self.settings.save()
        if not want:
            if self.sub_win is not None:
                try:
                    self.sub_win.destroy()
                except Exception:
                    pass
                self.sub_win = None
            return
        if self.sub_win is not None and self.sub_win.winfo_exists():
            return
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        self.sub_win = tk.Toplevel(self.root)
        self.sub_win.overrideredirect(True)
        self.sub_win.attributes("-topmost", True)
        self.sub_label = tk.Label(
            self.sub_win, text="", wraplength=int(sw * 0.8), justify="center",
            font=("Segoe UI", 22, "bold"), bg="#000000", fg="#ffffff",
            padx=16, pady=8)
        self.sub_label.pack()
        self.sub_win.update_idletasks()
        self.sub_win.geometry("+%d+%d" % ((sw - self.sub_win.winfo_width())
                                          // 2, sh - 190))

    # --- region picker ---
    def pick_region(self):
        top = tk.Toplevel(self.root)
        top.attributes("-fullscreen", True)
        top.attributes("-topmost", True)
        top.configure(bg="#101010")
        top.attributes("-alpha", 0.4)
        c = tk.Canvas(top, bg="#101010", highlightthickness=0, cursor="cross")
        c.pack(fill="both", expand=True)
        c.create_text(400, 30, text="drag a box over the area to watch "
                      "(esc to cancel)", fill="#ffffff",
                      font=("Segoe UI", 16))
        state = {"start": None, "rect": None}

        def press(e):
            state["start"] = (e.x, e.y)
            state["rect"] = c.create_rectangle(e.x, e.y, e.x, e.y,
                                               outline="#00ff88", width=2)

        def drag(e):
            if state["start"]:
                c.coords(state["rect"], state["start"][0], state["start"][1],
                         e.x, e.y)

        def release(e):
            if not state["start"]:
                return
            x1, y1 = state["start"]
            x2, y2 = e.x, e.y
            left, right = sorted((x1, x2))
            topy, boty = sorted((y1, y2))
            top.destroy()
            if right - left > 40 and boty - topy > 40:
                self.settings.data["region"] = [left, topy,
                                                right - left, boty - topy]
                self.settings.save()
                self.log_line("region set: " + str(
                    self.settings.data["region"]))
                self.set_status("region set")

        def esc(e):
            top.destroy()

        c.bind("<ButtonPress-1>", press)
        c.bind("<B1-Motion>", drag)
        c.bind("<ButtonRelease-1>", release)
        top.bind("<Escape>", esc)

    # --- profiles ---
    def load_profile(self, _=None):
        name = self.profile_box.get()
        prof = self.settings.data.get("profiles", {}).get(name)
        if not prof:
            return
        try:
            self.interval.set(str(prof.get("interval_seconds", 2.5)))
        except Exception:
            pass
        for k, v in prof.get("elements", {}).items():
            if k in self.element_vars:
                self.element_vars[k].set(bool(v))
        self.set_status("profile loaded: " + name)

    def save_profile(self):
        name = simpledialog.askstring("seer", "profile name:",
                                      parent=self.root)
        if not name:
            return
        self.settings.data.setdefault("profiles", {})[name] = {
            "interval_seconds": self.settings.data.get(
                "interval_seconds", 2.5),
            "elements": {k: bool(v.get())
                         for k, v in self.element_vars.items()},
        }
        self.settings.save()
        self.profile_box["values"] = list(
            self.settings.data["profiles"].keys())
        self.profile_box.set(name)
        self.set_status("profile saved: " + name)

    # --- core loop ---
    def show_frame(self, pil_img):
        def go():
            if self.filter_win is None or not self.filter_win.winfo_exists():
                return
            buf = io.BytesIO()
            pil_img.save(buf, "PNG")
            self.photo = tk.PhotoImage(
                data=base64.b64encode(buf.getvalue()).decode("ascii"))
            w = int(self.canvas.winfo_width()) or 480
            h = int(self.canvas.winfo_height()) or 270
            self.canvas.delete("all")
            self.canvas.create_image(w // 2, h // 2, image=self.photo)
        self.root.after(0, go)

    def log_line(self, text):
        def go():
            self.log.insert("end", text + "\n\n")
            self.log.see("end")
        self.root.after(0, go)

    def set_status(self, text):
        def go():
            self.status.set(text)
        self.root.after(0, go)

    def on_text(self, text):
        self.last_text = text

        def go():
            self.log.insert("end", text + "\n\n")
            self.log.see("end")
            if (self.sub_var.get() and self.sub_win is not None
                    and self.sub_win.winfo_exists()):
                self.sub_label.configure(text=text)
        self.root.after(0, go)
        if self.settings.data.get("speak", True):
            self.tts.say(text)

    def describe_now(self):
        if self.worker and self.worker.running:
            self.force_flag.set()
            self.worker.wake.set()

    def toggle(self):
        if self.worker and self.worker.running:
            self.worker.running = False
            self.worker.wake.set()
            self.worker = None
            self.rapid_lock = False
            self.start_btn.configure(text="Start describing")
            self.set_status("stopped - press " +
                            str(self.settings.data.get("hotkey", "`")))
            return
        self.rapid_lock = False
        brain = self.brain_key()
        self.settings.data["brain"] = brain
        if brain in CF_MODELS:
            if (not self.settings.data.get("cf_api_key")
                    or not self.settings.data.get("cf_account_id")):
                self.ask_cf()
                if not self.settings.data.get("cf_api_key"):
                    return
        elif not self.settings.data.get("api_key"):
            self.ask_key()
            if not self.settings.data.get("api_key"):
                return
        try:
            self.settings.data["interval_seconds"] = float(self.interval.get())
        except ValueError:
            self.settings.data["interval_seconds"] = 2.5
        self.settings.data["elements"] = {
            k: bool(v.get()) for k, v in self.element_vars.items()}
        self.settings.data["subtitles"] = bool(self.sub_var.get())
        self.settings.data["duck_volume"] = bool(self.duck_var.get())
        self.settings.data["rate"] = int(self.rate.get())
        vid = self.voice_map.get(self.voice_box.get(), "")
        self.settings.data["voice_id"] = vid
        self.settings.save()
        if self.settings.data.get("filter_on", True) and (
                self.filter_win is None
                or not self.filter_win.winfo_exists()):
            self.open_filter()
        self.sync_subtitles()
        self.tts.stop_current()
        self.worker = CaptureWorker(self.settings, self.on_text,
                                    self.set_status, self.show_frame,
                                    self.force_flag)
        self.worker.app = self
        self.worker.start()
        self.start_btn.configure(text="Stop")

    def open_filter(self):
        self.filter_win = tk.Toplevel(self.root)
        self.filter_win.title("seer filter")
        self.filter_win.attributes("-topmost", True)
        self.filter_win.configure(background="#000000")
        self.canvas = tk.Canvas(self.filter_win, width=480, height=270,
                                bg="#000000", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.filter_win.geometry("+60+60")

    def brain_key(self):
        want = self.brain_box.get()
        for label, key in BRAINS:
            if label == want:
                return key
        return "groq"

    def ask_cf(self):
        acct = simpledialog.askstring(
            "seer", "cloudflare account id (dashboard url or right side of"
            " the overview page)", parent=self.root)
        if not acct:
            return
        tok = simpledialog.askstring(
            "seer", "cloudflare api token with workers ai permission",
            parent=self.root, show="")
        if not tok:
            return
        self.settings.data["cf_account_id"] = acct.strip()
        self.settings.data["cf_api_key"] = tok.strip()
        self.settings.save()

    def ask_key(self):
        key = simpledialog.askstring(
            "seer", "paste your groq api key (saved next to the app)",
            parent=self.root, show="")
        if key:
            self.settings.data["api_key"] = key.strip()
            self.settings.save()

    def on_close(self):
        if self.worker:
            self.worker.running = False
            self.worker.wake.set()
        self.tts.alive = False
        with self.tts.cv:
            self.tts.cv.notify()
        self.root.destroy()


def main():
    root = tk.Tk()
    SeerApp(root)
    if os.environ.get("SEER_SMOKE"):
        root.after(7000, root.destroy)
    root.mainloop()


if __name__ == "__main__":
    main()
