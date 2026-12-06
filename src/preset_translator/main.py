#!/usr/bin/env python3
"""SillyTavern JSON Translator - single file, standard library only."""
import json, os, re, time, random, threading
import urllib.request, urllib.parse, urllib.error
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "translator_config.json")

TARGET_FIELDS = {
    "content", "new_group_chat_prompt", "new_example_chat_prompt",
    "continue_nudge_prompt", "wi_format", "personality_format",
    "group_nudge_prompt", "scenario_format", "new_chat_prompt",
    "impersonation_prompt", "bias_preset_selected", "assistant_impersonation",
    "assistant_prefill",
}

LANGUAGES = {
    "Portuguese": "pt", "Spanish": "es", "French": "fr", "German": "de",
    "Italian": "it", "Russian": "ru", "Polish": "pl", "Turkish": "tr",
    "Ukrainian": "uk", "Dutch": "nl", "Indonesian": "id", "Vietnamese": "vi",
    "Japanese": "ja", "Korean": "ko", "Chinese (Simplified)": "zh-CN",
    "Chinese (Traditional)": "zh-TW", "Arabic": "ar", "Hindi": "hi", "English": "en",
}

# name: (OpenAI-compatible base URL, default model)
PROVIDERS = {
    "OpenRouter": ("https://openrouter.ai/api/v1", "deepseek/deepseek-chat-v3-0324:free"),
    "Groq": ("https://api.groq.com/openai/v1", "llama-3.3-70b-versatile"),
    "NanoGPT": ("https://nano-gpt.com/api/v1", "gpt-4o-mini"),
}

CODE_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")      # left untouched
NAME_SWAP = {"{{char}}": "Jane", "{{user}}": "James"}  # so translators don't mangle macros
CHUNK_LIMIT = 4000
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


# ---------------------------------------------------------------- helpers

def http(url, data=None, headers=None, timeout=60):
    req = urllib.request.Request(url, data=data, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


def with_retry(fn, label, log, attempts=6):
    delay = 5
    for i in range(1, attempts + 1):
        try:
            return fn()
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            retryable, err = (e.code == 429 or e.code >= 500), f"HTTP {e.code}: {body}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            retryable, err = True, str(e)
        if not retryable or i == attempts:
            raise RuntimeError(f"{label} failed: {err}")
        log(f"{label}: {err[:120]} | retry {i}/{attempts - 1} in {delay}s")
        time.sleep(delay + random.random() * 2)
        delay = min(delay * 2, 120)


def chunks(text, limit=CHUNK_LIMIT):
    """Split on line boundaries (newlines kept) into pieces <= limit."""
    out, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            cut = line.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            if cur:
                out.append(cur); cur = ""
            out.append(line[:cut]); line = line[cut:]
        if cur and len(cur) + len(line) > limit:
            out.append(cur); cur = ""
        cur += line
    if cur:
        out.append(cur)
    return out


def find_fields(data):
    found = []
    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k in TARGET_FIELDS and isinstance(v, str) and v.strip():
                    found.append((node, k))
                elif isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(data)
    return found


# ---------------------------------------------------------------- translator

class Translator:
    def __init__(self, settings, log):
        self.s, self.log = settings, log
        self.cache, self.last = {}, 0.0

    def _pace(self, gap):
        wait = gap - (time.monotonic() - self.last)
        if wait > 0:
            time.sleep(wait)
        self.last = time.monotonic()

    def google(self, text):
        url = "https://translate.googleapis.com/translate_a/single?" + urllib.parse.urlencode(
            {"client": "gtx", "sl": "auto", "tl": self.s["code"], "dt": "t"})
        body = urllib.parse.urlencode({"q": text}).encode()
        def call():
            self._pace(0.6)
            data = json.loads(http(url, body, {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"}))
            return "".join(seg[0] for seg in data[0] if seg and seg[0])
        return with_retry(call, "Google", self.log)

    def llm(self, text):
        base = PROVIDERS[self.s["provider"]][0]
        angle = ("Translate text inside angle brackets (<...>) normally." if self.s["translate_angle"]
                 else "Leave anything inside angle brackets (<...>) exactly as is.")
        prompt = (f"Translate the following text into {self.s['lang']}.\n"
                  f"- Output ONLY the translation, nothing else.\n"
                  f"- Keep all line breaks and formatting exactly.\n"
                  f"- {angle}\n"
                  f"- Do not translate the names Jane and James.\n\n{text}")
        payload = json.dumps({"model": self.s["model"], "temperature": 0.1,
                              "messages": [{"role": "user", "content": prompt}]}).encode()
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.s['api_key']}"}
        def call():
            self._pace(0.5)
            data = json.loads(http(base + "/chat/completions", payload, headers, timeout=120))
            if "error" in data:
                raise RuntimeError(f"API error: {data['error']}")
            out = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
            out = re.sub(r"<think>[\s\S]*?</think>", "", out, flags=re.I).strip()
            if not out:
                raise ConnectionError("empty response")
            return out
        return with_retry(call, self.s["provider"], self.log)

    def _piece(self, piece):
        core = piece.strip()
        if not core or not re.search(r"[^\W\d_]", core):  # nothing translatable
            return piece
        lead = piece[:len(piece) - len(piece.lstrip())]
        trail = piece[len(piece.rstrip()):]
        if core not in self.cache:
            self.cache[core] = (self.llm if self.s["use_llm"] else self.google)(core)
        return lead + self.cache[core] + trail

    def _prose(self, text):
        if not text.strip():
            return text
        for macro, name in NAME_SWAP.items():
            text = text.replace(macro, name)
        out = "".join(self._piece(c) for c in chunks(text))
        for macro, name in NAME_SWAP.items():
            out = re.sub(rf"\b{name}\b", macro, out)
        return out

    def translate(self, text):
        out, pos = [], 0
        for m in CODE_RE.finditer(text):
            out += [self._prose(text[pos:m.start()]), m.group(0)]
            pos = m.end()
        out.append(self._prose(text[pos:]))
        return "".join(out)


# ---------------------------------------------------------------- GUI

def load_config():
    cfg = {"lang": "Portuguese", "use_llm": False, "provider": "OpenRouter",
           "keys": {}, "models": {}, "translate_angle": False, "output_dir": ""}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    if cfg["lang"] not in LANGUAGES: cfg["lang"] = "Portuguese"
    if cfg["provider"] not in PROVIDERS: cfg["provider"] = "OpenRouter"
    return cfg


class App:
    def __init__(self, root):
        self.root, self.cfg = root, load_config()
        root.title("SillyTavern JSON Translator")
        root.geometry("760x620"); root.minsize(640, 520)
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.lang = tk.StringVar(value=self.cfg["lang"])
        self.use_llm = tk.BooleanVar(value=self.cfg["use_llm"])
        self.provider = tk.StringVar(value=self.cfg["provider"])
        self.key, self.model = tk.StringVar(), tk.StringVar()
        self.angle = tk.BooleanVar(value=self.cfg["translate_angle"])
        self.outdir = tk.StringVar(value=self.cfg["output_dir"])
        self.shown_provider = self.provider.get()
        self._load_provider_fields()

        f = ttk.Frame(root, padding=12); f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)

        ttk.Label(f, text="Language:").grid(row=0, column=0, sticky="w")
        ttk.Combobox(f, textvariable=self.lang, values=list(LANGUAGES), state="readonly",
                     width=24).grid(row=0, column=1, sticky="w")

        eng = ttk.Frame(f); eng.grid(row=1, column=0, columnspan=3, sticky="w", pady=6)
        ttk.Radiobutton(eng, text="Google Translate (free)", variable=self.use_llm, value=False,
                        command=self._toggle_llm).pack(side="left")
        ttk.Radiobutton(eng, text="LLM (better quality)", variable=self.use_llm, value=True,
                        command=self._toggle_llm).pack(side="left", padx=12)

        self.llm_box = ttk.LabelFrame(f, text="LLM settings", padding=8)
        self.llm_box.columnconfigure(1, weight=1)
        ttk.Label(self.llm_box, text="Provider:").grid(row=0, column=0, sticky="w")
        cb = ttk.Combobox(self.llm_box, textvariable=self.provider, values=list(PROVIDERS),
                          state="readonly", width=15)
        cb.grid(row=0, column=1, sticky="w")
        cb.bind("<<ComboboxSelected>>", self._provider_changed)
        ttk.Label(self.llm_box, text="API key:").grid(row=1, column=0, sticky="w")
        ttk.Entry(self.llm_box, textvariable=self.key, show="*").grid(row=1, column=1, sticky="ew", pady=2)
        ttk.Label(self.llm_box, text="Model:").grid(row=2, column=0, sticky="w")
        ttk.Entry(self.llm_box, textvariable=self.model).grid(row=2, column=1, sticky="ew", pady=2)
        ttk.Checkbutton(self.llm_box, text="Also translate text inside <...>",
                        variable=self.angle).grid(row=3, column=0, columnspan=2, sticky="w")

        ttk.Label(f, text="Save to:").grid(row=3, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(f, textvariable=self.outdir).grid(row=3, column=1, sticky="ew", padx=4, pady=(8, 0))
        ttk.Button(f, text="Browse", command=self._browse).grid(row=3, column=2, pady=(8, 0))
        ttk.Label(f, text="(leave empty to save next to each original file)",
                  foreground="gray").grid(row=4, column=1, sticky="w")

        ttk.Label(f, text="Files:").grid(row=5, column=0, sticky="nw", pady=(8, 0))
        self.files = tk.Listbox(f, selectmode="extended", height=8)
        self.files.grid(row=5, column=1, sticky="nsew", padx=4, pady=(8, 0))
        f.rowconfigure(5, weight=1)
        btns = ttk.Frame(f); btns.grid(row=5, column=2, sticky="n", pady=(8, 0))
        self.add_btn = ttk.Button(btns, text="Add", command=self._add_files); self.add_btn.pack(fill="x")
        self.rm_btn = ttk.Button(btns, text="Remove", command=self._remove_files); self.rm_btn.pack(fill="x", pady=2)

        self.bar = ttk.Progressbar(f, mode="determinate")
        self.bar.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(10, 4))
        self.logbox = tk.Text(f, height=7, state="disabled", wrap="word")
        self.logbox.grid(row=7, column=0, columnspan=3, sticky="nsew")
        self.start_btn = ttk.Button(f, text="Start Translation", command=self.start)
        self.start_btn.grid(row=8, column=0, columnspan=3, pady=(10, 0))

        self._toggle_llm()

    # --- settings plumbing
    def _load_provider_fields(self):
        p = self.provider.get()
        self.key.set(self.cfg["keys"].get(p, ""))
        self.model.set(self.cfg["models"].get(p) or PROVIDERS[p][1])

    def _store_provider_fields(self):
        self.cfg["keys"][self.shown_provider] = self.key.get().strip()
        self.cfg["models"][self.shown_provider] = self.model.get().strip()

    def _provider_changed(self, _=None):
        self._store_provider_fields()
        self.shown_provider = self.provider.get()
        self._load_provider_fields()

    def _toggle_llm(self):
        if self.use_llm.get():
            self.llm_box.grid(row=2, column=0, columnspan=3, sticky="ew")
        else:
            self.llm_box.grid_remove()

    def save_config(self):
        self._store_provider_fields()
        self.cfg.update(lang=self.lang.get(), use_llm=self.use_llm.get(), provider=self.provider.get(),
                        translate_angle=self.angle.get(), output_dir=self.outdir.get().strip())
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, indent=2)
        except OSError as e:
            print(f"Could not save config: {e}")

    def close(self):
        self.save_config()
        self.root.destroy()

    # --- UI actions
    def _browse(self):
        d = filedialog.askdirectory(title="Save translated files to...")
        if d: self.outdir.set(d)

    def _add_files(self):
        existing = set(self.files.get(0, "end"))
        for p in filedialog.askopenfilenames(filetypes=[("JSON", "*.json"), ("All files", "*.*")]):
            if p not in existing: self.files.insert("end", p)

    def _remove_files(self):
        for i in reversed(self.files.curselection()): self.files.delete(i)

    def log(self, msg):
        print(msg)
        def write():
            self.logbox.config(state="normal")
            self.logbox.insert("end", msg + "\n"); self.logbox.see("end")
            self.logbox.config(state="disabled")
        self.root.after(0, write)

    def _progress(self, fi, nfiles, i, nfields):
        pct = (fi + (i / nfields if nfields else 1)) / nfiles * 100
        self.root.after(0, lambda: self.bar.config(value=pct))

    def _set_busy(self, busy):
        for b in (self.start_btn, self.add_btn, self.rm_btn):
            b.config(state="disabled" if busy else "normal")

    # --- the actual work
    def start(self):
        self.save_config()
        files = list(self.files.get(0, "end"))
        if not files:
            return messagebox.showwarning("No files", "Add some JSON files first.")
        s = {"lang": self.lang.get(), "code": LANGUAGES[self.lang.get()], "use_llm": self.use_llm.get(),
             "provider": self.provider.get(), "api_key": self.key.get().strip(),
             "model": self.model.get().strip(), "translate_angle": self.angle.get(),
             "output_dir": self.outdir.get().strip()}
        if s["use_llm"] and not (s["api_key"] and s["model"]):
            return messagebox.showerror("Missing settings", "Enter an API key and model.")
        if s["output_dir"] and not os.path.isdir(s["output_dir"]):
            return messagebox.showerror("Bad folder", "The 'Save to' folder doesn't exist.")
        self._set_busy(True); self.bar.config(value=0)
        threading.Thread(target=self._work, args=(files, s), daemon=True).start()

    def _work(self, files, s):
        tr = Translator(s, self.log)
        ok, failed = 0, []
        for fi, path in enumerate(files):
            name = os.path.basename(path)
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                fields = find_fields(data)
                self.log(f"{name}: {len(fields)} field(s) to translate")
                for i, (node, key) in enumerate(fields):
                    self._progress(fi, len(files), i, len(fields))
                    node[key] = tr.translate(node[key])
                base, ext = os.path.splitext(name)
                out = os.path.join(s["output_dir"] or os.path.dirname(path), f"{base}_{s['code']}{ext or '.json'}")
                with open(out, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=4, ensure_ascii=False)
                self.log(f"Saved: {out}"); ok += 1
            except Exception as e:
                failed.append(name); self.log(f"FAILED {name}: {e}")
        self.root.after(0, self._done, ok, failed)

    def _done(self, ok, failed):
        self._set_busy(False); self.bar.config(value=100)
        if failed:
            messagebox.showwarning("Finished with errors",
                                   f"{ok} file(s) translated.\nFailed (not saved): {', '.join(failed)}\n\nSee the log for details.")
        else:
            messagebox.showinfo("Done", f"{ok} file(s) translated.")


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()