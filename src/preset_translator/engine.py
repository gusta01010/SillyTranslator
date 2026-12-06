import json
import os
import re
import time
import random
import threading
from deep_translator import GoogleTranslator
from groq import Groq
from openai import OpenAI

CONFIG_FILE = "./config.json"
LANGUAGES_FILE = "./lang/lang_data.json"
CHUNK_LIMIT = 4500

TARGET_FIELDS = {
    "content", "new_group_chat_prompt", "new_example_chat_prompt",
    "continue_nudge_prompt", "wi_format", "personality_format",
    "group_nudge_prompt", "scenario_format", "new_chat_prompt",
    "impersonation_prompt", "bias_preset_selected", "assistant_impersonation",
    "assistant_prefill"
}

# Code blocks / inline code are left untouched
CODE_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")
# Google mangles {{char}}, so swap in names it won't translate, then swap back
VARS = {"{{char}}": "Jane", "{{user}}": "James"}

LLM_BASE_URLS = {
    "openrouter": "https://openrouter.ai/api/v1",
    "nanogpt": "https://nano-gpt.com/api/v1",
}


def load_json_safe(filepath, default=None):
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        if os.path.exists(filepath):
            print(f"Error loading {filepath}: {e}")
        return default if default is not None else {}


def save_json(filepath, data):
    try:
        os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
        return True
    except OSError as e:
        print(f"Error saving {filepath}: {e}")
        return False


class TranslationConfig:
    DEFAULTS = {
        "silly_tavern_path": "", "last_used_language": "pt",
        "translate_angle": False, "save_location": "silly",
        "use_llm_translation": False, "llm_provider": "openrouter",
        "openrouter_api_key": "", "openrouter_model": "mistralai/mistral-7b-instruct:free",
        "groq_api_key": "", "groq_model": "llama3-8b-8192",
        "nanogpt_api_key": "", "nanogpt_model": "gpt-4o",
    }

    def __init__(self):
        loaded = load_json_safe(CONFIG_FILE)
        self.data = {**self.DEFAULTS, **loaded}
        if self.data != loaded:
            save_json(CONFIG_FILE, self.data)

        lang_data = load_json_safe(LANGUAGES_FILE, {"languages": {"pt": "Portuguese"}})
        self.languages = lang_data.get("languages", {"pt": "Portuguese"})
        self.current_lang = self.data.get("last_used_language", "pt")
        if self.current_lang not in self.languages:
            self.current_lang = "pt"

    def save(self):
        save_json(CONFIG_FILE, self.data)

    def get_lang_code(self, native_name):
        return next((c for c, n in self.languages.items() if n == native_name), None)

    def get_native_name(self, code):
        return self.languages.get(code, "English")


class TranslationEngine:
    def __init__(self):
        self._lock = threading.Lock()
        self._last_call = 0.0
        self._clients = {}

    # ---------- plumbing ----------

    def _throttle(self, min_interval):
        with self._lock:
            wait = min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

    def _retry(self, fn, what, min_interval=0.0, attempts=5):
        delay = 2.0
        for attempt in range(1, attempts + 1):
            self._throttle(min_interval)
            try:
                return fn()
            except Exception as e:
                if attempt == attempts:
                    raise ConnectionError(f"{what} failed after {attempts} attempts: {e}") from e
                print(f"{what} error ({attempt}/{attempts}): {e} - retrying in {delay:.0f}s")
                time.sleep(delay + random.random())
                delay = min(delay * 2, 60)

    @staticmethod
    def _chunks(text, limit=CHUNK_LIMIT):
        """Split on line boundaries (keeping newlines) into pieces <= limit."""
        chunks, current = [], ""
        for line in text.splitlines(keepends=True):
            while len(line) > limit:  # single absurdly long line
                cut = line.rfind(" ", 0, limit)
                cut = cut if cut > 0 else limit
                if current:
                    chunks.append(current)
                    current = ""
                chunks.append(line[:cut])
                line = line[cut:]
            if current and len(current) + len(line) > limit:
                chunks.append(current)
                current = ""
            current += line
        if current:
            chunks.append(current)
        return chunks

    @staticmethod
    def _keep_whitespace(piece, fn):
        """Translate the core of a piece, preserving leading/trailing whitespace."""
        core = piece.strip()
        if not core or not re.search(r"[^\W\d_]", core):  # nothing translatable
            return piece
        lead = piece[:len(piece) - len(piece.lstrip())]
        trail = piece[len(piece.rstrip()):]
        return lead + fn(core) + trail

    # ---------- backends ----------

    def _google(self, text, lang_code):
        translator = GoogleTranslator(source="auto", target=lang_code)
        result = self._retry(lambda: translator.translate(text), "Google Translate", min_interval=0.3)
        return result if result else text

    def _get_client(self, provider, api_key):
        key = (provider, api_key)
        if key not in self._clients:
            if provider == "groq":
                self._clients[key] = Groq(api_key=api_key)
            else:
                self._clients[key] = OpenAI(base_url=LLM_BASE_URLS[provider], api_key=api_key)
        return self._clients[key]

    def _llm(self, text, lang_name, cfg, translate_angle):
        client = self._get_client(cfg["provider"], cfg["api_key"])
        angle_rule = ("Translate text inside angle brackets (<...>) normally."
                      if translate_angle else
                      "Leave anything inside angle brackets (<...>) exactly as is.")
        prompt = (
            f"Translate the following text into {lang_name}.\n"
            f"- Output ONLY the translation, nothing else.\n"
            f"- Keep all line breaks and formatting exactly.\n"
            f"- {angle_rule}\n"
            f"- Do not translate the names Jane and James.\n\n"
            f"{text}"
        )

        def call():
            resp = client.chat.completions.create(
                model=cfg["model"],
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                timeout=90.0,
            )
            out = resp.choices[0].message.content
            if not out:
                raise ValueError("Empty response from LLM")
            # Strip reasoning-model thinking blocks only (NOT all tags)
            out = re.sub(r"<think>[\s\S]*?</think>", "", out, flags=re.IGNORECASE)
            return out.strip()

        return self._retry(call, f"{cfg['provider']} LLM", min_interval=0.5)

    # ---------- public API ----------

    def _translate_prose(self, text, fn):
        if not text.strip():
            return text
        for var, name in VARS.items():
            text = text.replace(var, name)
        result = "".join(self._keep_whitespace(c, fn) for c in self._chunks(text))
        for var, name in VARS.items():
            result = re.sub(rf"\b{name}\b", var, result)
        return result

    def translate_text(self, text, target_lang_code=None, target_lang_name=None,
                       use_llm=False, llm_config=None, translate_angle=False, **_):
        if not isinstance(text, str) or not text.strip():
            return text

        if use_llm and llm_config:
            fn = lambda t: self._llm(t, target_lang_name, llm_config, translate_angle)
        else:
            fn = lambda t: self._google(t, target_lang_code)

        # Translate prose between code segments; code is passed through untouched
        out, pos = [], 0
        for m in CODE_RE.finditer(text):
            out.append(self._translate_prose(text[pos:m.start()], fn))
            out.append(m.group(0))
            pos = m.end()
        out.append(self._translate_prose(text[pos:], fn))
        return "".join(out)

    def translate_json_data(self, data, on_progress=None, **kwargs):
        items = []

        def find(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    if k in TARGET_FIELDS and isinstance(v, str) and v.strip():
                        items.append((node, k))
                    elif isinstance(v, (dict, list)):
                        find(v)
            elif isinstance(node, list):
                for v in node:
                    find(v)

        find(data)
        total = len(items)
        for i, (container, key) in enumerate(items):
            if on_progress:
                on_progress(i, total)
            try:
                container[key] = self.translate_text(container[key], **kwargs)
            except Exception as e:
                raise RuntimeError(f"Failed on field '{key}' ({i + 1}/{total}): {e}") from e

        if on_progress:
            on_progress(total, total)
        return data