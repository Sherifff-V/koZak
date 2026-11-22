"""
KoZak — локальный голосовой агент на базе Ollama.
"""
import sys
import os
import re
import json
import html
import time
import queue
import array
import math
import logging
import threading
import faulthandler
import collections
import difflib
import platform
import subprocess
from pathlib import Path

import requests
from PySide6.QtCore import Qt, QThread, Signal, QTimer, QRectF, QPoint
from PySide6.QtGui import (QColor, QPainter, QLinearGradient, QRadialGradient,
                           QPainterPath, QPen, QIcon, QPixmap, QCursor)
from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout,
                               QLabel, QPushButton, QPlainTextEdit, QScrollArea,
                               QComboBox, QSizeGrip, QMessageBox,
                               QSystemTrayIcon, QMenu)

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
MODELS_DIR = APP_DIR / "models"          # models/ru  и  models/en  (Vosk)
IS_WIN = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"

LIME = "#B4FF1A"
LIME_DARK = "#7FD400"

DEFAULT_CONFIG = {
    "host": "http://localhost:11434",
    "model": "",
    "lang": "ru",                       # ru | en  — язык команд после «KoZak»
    "workspace": str(Path.home() / "KoZak"),
    "wake_words": ["козак", "казак", "кузак", "козаки", "казаки", "козака", "казака",
                   "kozak", "cossack", "cozak"],
    "command_timeout_sec": 10,
    "input_device": None,               # индекс или имя микрофона (см. logs/), None = по умолчанию
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    except Exception:
        pass
    # старые config.json хранят короткий список — всегда добавляем стандартные слова
    cfg["wake_words"] = list(dict.fromkeys(list(DEFAULT_CONFIG["wake_words"]) + list(cfg["wake_words"])))
    return cfg


# ───────────────────────── Логи (папка logs/ рядом с программой) ─────────────────────────

LOG_DIR = APP_DIR / "logs"
log = logging.getLogger("kozak")
LOG_PATH = None


def setup_logging():
    """Один файл на запуск: logs/kozak_ГГГГММДД_ЧЧММСС.log (хранятся 10 последних)."""
    global LOG_PATH
    LOG_DIR.mkdir(exist_ok=True)
    olds = sorted(LOG_DIR.glob("kozak_*.log"))
    for f in olds[:-9]:
        try:
            f.unlink()
        except Exception:
            pass
    LOG_PATH = LOG_DIR / f"kozak_{time.strftime('%Y%m%d_%H%M%S')}.log"
    fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
    fh.setFormatter(logging.Formatter(
        "%(asctime)s.%(msecs)03d %(levelname)-7s [%(threadName)s] %(message)s", "%H:%M:%S"))
    log.setLevel(logging.DEBUG)
    log.addHandler(fh)
    if sys.stderr is not None:
        sh = logging.StreamHandler()
        sh.setLevel(logging.INFO)
        sh.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
        log.addHandler(sh)

    def _hook(t, v, tb):
        log.error("НЕОБРАБОТАННАЯ ОШИБКА", exc_info=(t, v, tb))

    sys.excepthook = _hook
    threading.excepthook = lambda a: log.error(
        "ОШИБКА В ПОТОКЕ %s", getattr(a.thread, "name", "?"),
        exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    try:
        faulthandler.enable(open(LOG_DIR / "faulthandler.log", "a"))
    except Exception:
        pass
    log.info("=== KoZak запущен, лог: %s ===", LOG_PATH)


def log_environment(cfg):
    from importlib import metadata
    log.info("Python %s | %s %s", sys.version.split()[0], platform.system(), platform.version())
    for pkg in ("PySide6", "vosk", "sounddevice", "requests"):
        try:
            log.info("пакет %s %s", pkg, metadata.version(pkg))
        except Exception:
            log.warning("пакет %s НЕ УСТАНОВЛЕН", pkg)
    log.info("APP_DIR=%s", APP_DIR)
    log.info("config: %s", json.dumps(cfg, ensure_ascii=False))
    if MODELS_DIR.is_dir():
        log.info("содержимое models/: %s", [p.name for p in MODELS_DIR.iterdir()])
    else:
        log.warning("папки models/ нет: %s", MODELS_DIR)
    for code in ("ru", "en"):
        d = find_model_dir(code)
        log.info("модель %s: %s", code, d if d else "НЕ НАЙДЕНА")
    try:
        import sounddevice as sd
        log.info("устройства по умолчанию (вход, выход): %s", sd.default.device)
        for i, dv in enumerate(sd.query_devices()):
            if dv["max_input_channels"] > 0:
                log.info("  вход[%d] %s | каналов=%d | частота=%s | hostapi=%s", i, dv["name"],
                         dv["max_input_channels"], dv["default_samplerate"], dv["hostapi"])
    except Exception as e:
        log.warning("sounddevice: %s", e)
    try:
        r = requests.get(f"{cfg['host']}/api/tags", timeout=3)
        log.info("ollama: HTTP %s, модели: %s", r.status_code, [m["name"] for m in r.json().get("models", [])])
    except Exception as e:
        log.warning("ollama недоступен: %s", e)


def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    except Exception:
        pass


# ───────────────────────── Инструменты агента ─────────────────────────

ALIASES_WIN = {
    "проводник": "explorer", "explorer": "explorer",
    "блокнот": "notepad", "notepad": "notepad",
    "калькулятор": "calc", "calculator": "calc", "calc": "calc",
    "терминал": "wt", "cmd": "cmd", "powershell": "powershell",
}


class Tools:
    def __init__(self, cfg):
        self.cfg = cfg
        try:
            self.ws          # создаём рабочую папку сразу
        except Exception:
            log.exception("не удалось создать рабочую папку")

    @property
    def ws(self) -> Path:
        p = Path(self.cfg["workspace"])
        p.mkdir(parents=True, exist_ok=True)
        return p

    @staticmethod
    def _dec(b: bytes) -> str:
        if not b:
            return ""
        try:
            return b.decode("utf-8")
        except UnicodeDecodeError:
            return b.decode("cp866" if IS_WIN else "latin-1", errors="replace")

    def resolve(self, path: str) -> Path:
        path = str(path).strip().strip('"').strip("'")
        unc = path.startswith("\\\\") and not path.startswith("\\\\\\")
        path = re.sub(r"\\+", r"\\", path)          # модель часто двоит обратные слэши
        if unc:
            path = "\\" + path
        p = Path(os.path.expandvars(os.path.expanduser(path)))
        return p if p.is_absolute() else self.ws / p

    @staticmethod
    def needs_confirm(tool: str) -> bool:
        return tool in ("run_command", "write_file")

    def run(self, tool: str, args: dict) -> str:
        log.info("инструмент %s %s", tool, json.dumps(args, ensure_ascii=False)[:500])
        try:
            fn = getattr(self, "t_" + tool, None)
            if fn is None:
                res = f"Неизвестный инструмент: {tool}"
            else:
                res = str(fn(**args))
        except Exception as e:
            log.exception("ошибка инструмента %s", tool)
            res = f"Ошибка {tool}: {e}"
        log.info("результат %s: %s", tool, res[:500].replace("\n", " | "))
        return res

    # --- реализации ---
    def t_open_path(self, path: str = "~"):
        p = self.resolve(path)
        if not p.exists():
            return f"Путь не найден: {p}"
        if IS_WIN:
            os.startfile(str(p))
        elif IS_MAC:
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
        return f"Открыто: {p}"

    def t_open_url(self, url: str):
        import webbrowser
        webbrowser.open(url)
        return f"Открыт URL: {url}"

    def t_launch(self, app: str):
        name = app.strip()
        if IS_WIN:
            exe = ALIASES_WIN.get(name.lower(), name)
            subprocess.Popen(f'start "" "{exe}"', shell=True)
        elif IS_MAC:
            subprocess.Popen(["open", "-a", name])
        else:
            subprocess.Popen([name])
        return f"Запущено: {name}"

    def t_list_dir(self, path: str = "."):
        p = self.resolve(path)
        items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        out = [("[D] " if i.is_dir() else "    ") + i.name for i in items[:200]]
        return f"{p}:\n" + "\n".join(out)

    def t_read_file(self, path: str):
        p = self.resolve(path)
        txt = p.read_text(encoding="utf-8", errors="replace")
        return txt[:8000] + ("\n…[обрезано]" if len(txt) > 8000 else "")

    def t_write_file(self, path: str, content: str):
        p = self.resolve(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"Записано {len(content)} симв. в {p}"

    def t_run_command(self, cmd: str):
        r = subprocess.run(cmd, shell=True, cwd=str(self.ws), capture_output=True, timeout=60)
        out = self._dec(r.stdout) + self._dec(r.stderr)
        return f"exit={r.returncode}\n{out[:4000]}"

    def t_now(self):
        days = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
        return time.strftime("Сейчас %H:%M, ") + days[time.localtime().tm_wday] + time.strftime(", %d.%m.%Y")

    def t_list_apps(self):
        """Запущенные приложения (процессы с открытыми окнами)."""
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if IS_WIN:
            ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
                  "Get-Process | Where-Object {$_.MainWindowTitle} | "
                  "ForEach-Object { $_.ProcessName + ' | ' + $_.MainWindowTitle }")
            cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps]
        elif IS_MAC:
            cmd = ["osascript", "-e", 'tell application "System Events" to get name of '
                                      '(processes where background only is false)']
        else:
            cmd = ["bash", "-c", "wmctrl -l 2>/dev/null || ps -eo comm --sort=-%mem | head -30"]
        r = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=flags)
        lines = [l.strip() for l in self._dec(r.stdout).splitlines() if l.strip()]
        lines = list(dict.fromkeys(lines))[:60]
        if not lines:
            return "Не удалось получить список приложений: " + self._dec(r.stderr)[:300]
        return "Запущенные приложения:\n" + "\n".join(lines)


def build_system_prompt(cfg):
    os_name = platform.system()
    return f"""You are KoZak, a local desktop assistant and coding helper. OS: {os_name}.
Workspace folder (default for relative paths): {Path(cfg['workspace']).as_posix()}
Home: {Path.home().as_posix()}  (Desktop, Downloads, Documents are inside it)
In JSON paths always use forward slashes (C:/Users/name/file.txt), never backslashes.
Answer in the same language as the user (Russian or English). Be concise.

You can control the computer by emitting action blocks. Format (strict JSON, one block per action):
```action
{{"tool": "TOOL_NAME", "args": {{...}}}}
```
Tools:
- open_path {{"path": "..."}}        open a folder/file in the default app (Explorer/Finder)
- open_url {{"url": "..."}}          open a web page
- launch {{"app": "..."}}            start an application (e.g. "explorer", "notepad", "chrome", "code")
- list_dir {{"path": "..."}}         list a directory
- read_file {{"path": "..."}}        read a text file
- write_file {{"path": "...", "content": "..."}}   create/overwrite a file (user confirms)
- run_command {{"cmd": "..."}}       run a shell command (user confirms)
- list_apps {{}}                      list running apps (ONLY if the user asks which apps are running)

Rules: after list_dir/read_file/run_command you will receive "TOOL RESULTS"; then continue or give the final answer.
Use a tool ONLY when the user explicitly asks to open, launch, create, read, list or run something.
Greetings, questions, time, chit-chat, explanations and code help: reply with plain text and NO action block.
Code goes into fenced blocks. Never invent tool results. Always put the action JSON inside the ```action fence.

Examples:
User: открой проводник
```action
{{"tool": "open_path", "args": {{"path": "~"}}}}
```
User: create hello.py that prints hi
```action
{{"tool": "write_file", "args": {{"path": "hello.py", "content": "print('hi')"}}}}
```
User: привет
Привет! Чем помочь?
User: что ты можешь?
I can open folders, sites and apps, read and write files, run commands and help with code."""


# ---- helpers begin
FEEDBACK_TOOLS = ("list_dir", "read_file", "run_command", "write_file")


def _find_json_objects(text: str):
    dec = json.JSONDecoder()
    i = 0
    while True:
        i = text.find("{", i)
        if i < 0:
            return
        try:
            obj, end = dec.raw_decode(text, i)
            yield i, end, obj
            i = end
        except ValueError:
            i += 1


def _is_action(d) -> bool:
    return isinstance(d, dict) and isinstance(d.get("tool"), str)


def parse_actions(text: str):
    """Ищет действия в любом виде: в ```action, ```json или просто голым JSON."""
    acts = []
    for _, _, d in _find_json_objects(text):
        if _is_action(d):
            args = d.get("args") or {}
            acts.append((d["tool"], args if isinstance(args, dict) else {}))
    return acts


def strip_actions(text: str) -> str:
    """Заменяет JSON-действия (в т.ч. недописанные при стриминге) на «⚙ tool»."""
    out, last = [], 0
    for s, e, d in _find_json_objects(text):
        if _is_action(d):
            out.append(text[last:s])
            out.append("⚙ " + d["tool"])
            last = e
    out.append(text[last:])
    t = "".join(out)
    t = re.sub(r"```(?:action|json)?\s*(⚙ \w+)\s*```", r"\1", t)
    t = re.sub(r"(?:```(?:action|json)?\s*)?\{\s*\"tool\".*\Z", "⚙ …", t, flags=re.S)
    t = re.sub(r"```(?:action|json)?\s*\Z", "", t)
    return t


def wrap_long(s: str, n: int = 28) -> str:
    """Вставляет невидимые разрывы в длинные «слова» (пути, URL), чтобы текст переносился."""
    return re.sub(r"(\S{%d})(?=\S)" % n, "\\1\u200b", s)


QUICK_VERBS = ("открой", "открыть", "запусти", "запустить", "включи", "покажи",
               "open", "launch", "start", "run", "show")


def _quick_table():
    if IS_WIN:
        notepad, calc, term = "notepad", "calc", "cmd"
    elif IS_MAC:
        notepad, calc, term = "TextEdit", "Calculator", "Terminal"
    else:
        notepad, calc, term = "gedit", "gnome-calculator", "x-terminal-emulator"
    return [
        (("проводник", "explorer", "file manager", "файловый менеджер"), ("open_path", {"path": "~"})),
        (("загрузк", "downloads"), ("open_path", {"path": "~/Downloads"})),
        (("документ", "documents"), ("open_path", {"path": "~/Documents"})),
        (("рабочий стол", "рабочего стола", "desktop"), ("open_path", {"path": "~/Desktop"})),
        (("рабочую папку", "workspace"), ("open_path", {"path": "."})),
        (("браузер", "browser"), ("open_url", {"url": "https://www.google.com"})),
        (("youtube", "ютуб", "ютьюб"), ("open_url", {"url": "https://www.youtube.com"})),
        (("блокнот", "notepad"), ("launch", {"app": notepad})),
        (("калькулятор", "calculator"), ("launch", {"app": calc})),
        (("терминал", "консоль", "terminal", "командную строку"), ("launch", {"app": term})),
    ]


_NUMWORDS = {"один": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5,
             "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_COUNT_RE = re.compile(r"\b(\d+|один|одну|два|две|три|четыре|пять|one|two|three|four|five)\s*(?:раза|раз|times|time|x)\b")
_APPS_RE = re.compile(r"(запущен\w*\s+(приложен|программ|процесс)|(приложен|программ|процесс)\w*.{0,25}запущен"
                      r"|что\s+(сейчас\s+)?(запущено|открыто)|running\s+(apps|applications|programs|processes)"
                      r"|list\s+(running\s+)?(apps|processes))")


_TIME_RE = re.compile(r"(сколько\s+(сейчас\s+)?врем|который\s+(сейчас\s+)?час|какое\s+(сегодня\s+)?число"
                      r"|какая\s+(сегодня\s+)?дата|what\s+time|what('s| is)\s+the\s+(time|date))")
_STOP_WORDS = {"стоп", "отмена", "отмени", "хватит", "остановись", "перестань", "stop", "cancel"}


def is_stop(text: str) -> bool:
    words = re.findall(r"\w+", text.lower())
    return 0 < len(words) <= 2 and all(w in _STOP_WORDS for w in words)


def _quick_count(t: str) -> int:
    for w, n in (("дважды", 2), ("трижды", 3), ("twice", 2)):
        if w in t:
            return n
    m = _COUNT_RE.search(t)
    if m:
        v = m.group(1)
        return max(1, min(int(v) if v.isdigit() else _NUMWORDS.get(v, 1), 5))
    return 1


def quick_intent(text: str):
    """Простые команды выполняются сразу, без модели. Возвращает (tool, args, сколько_раз) или None."""
    t = text.lower()
    if _APPS_RE.search(t):
        return ("list_apps", {}, 1)
    if _TIME_RE.search(t):
        return ("now", {}, 1)
    words = re.findall(r"[\w.\-]+", t)
    if words and words[0] in ("пожалуйста", "please") and len(words) > 1:
        words = words[1:]
    if not words or len(words) > 7 or words[0] not in QUICK_VERBS:
        return None
    rest = " ".join(words[1:])
    for keys, intent in _quick_table():
        if any(k in rest for k in keys):
            return (intent[0], intent[1], _quick_count(rest))
    return None


def _norm_tok(t: str) -> str:
    return re.sub(r"[^\w]", "", t.lower())


def find_wake(text: str, wakes, thr: float = 0.8):
    """Индекс слова-активатора в тексте (с учётом неточного распознавания) или None."""
    for i, tok in enumerate(text.split()):
        t = _norm_tok(tok)
        if len(t) < 4:
            continue
        for w in wakes:
            if t == w or difflib.SequenceMatcher(None, t, w).ratio() >= thr:
                return i
    return None


def strip_wake(text: str, wakes) -> str:
    """Убирает всё до слова-активатора включительно: «ну козак открой проводник» → «открой проводник»."""
    i = find_wake(text, wakes)
    toks = text.split()
    return " ".join(toks[i + 1:]) if i is not None else text
# ---- helpers end


# ───────────────────────── Ollama (стриминг) ─────────────────────────

class AgentWorker(QThread):
    token = Signal(str)
    finished_ok = Signal()
    failed = Signal(str)

    def __init__(self, host, model, messages):
        super().__init__()
        self.host, self.model, self.messages = host, model, messages
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        try:
            r = requests.post(f"{self.host}/api/chat",
                              json={"model": self.model, "messages": self.messages,
                                    "stream": True,
                                    "options": {"temperature": 0.3}},
                              stream=True, timeout=(5, 600))
            if r.status_code != 200:
                self.failed.emit(f"Ollama: HTTP {r.status_code} — {r.text[:200]}")
                return
            for line in r.iter_lines():
                if self._stop:
                    break
                if not line:
                    continue
                d = json.loads(line)
                if "error" in d:
                    self.failed.emit(d["error"])
                    return
                tok = d.get("message", {}).get("content", "")
                if tok:
                    self.token.emit(tok)
                if d.get("done"):
                    break
            self.finished_ok.emit()
        except Exception as e:
            self.failed.emit(f"Нет связи с Ollama ({self.host}): {e}")


# ───────────────────────── Голос (Vosk, офлайн) ─────────────────────────

MODEL_URLS = {
    "ru": "https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip",
    "en": "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip",
}

WAKE_GRAMMAR = {
    "ru": ["козак", "казак", "козаки", "казаки", "козака", "казака", "кузак"],
    "en": ["kozak", "cossack", "cossacks", "cozak"],
}


def find_model_dir(code: str):
    """Ищет модель Vosk: models/<code>, вложенную папку или models/vosk-model-*-<code>-*."""
    def inner(base: Path):
        if not base.is_dir():
            return None
        if (base / "am").exists() or (base / "conf").exists():
            return base
        for sub in sorted(base.iterdir()):
            if sub.is_dir() and ((sub / "am").exists() or (sub / "conf").exists()):
                return sub
        return None

    found = inner(MODELS_DIR / code)
    if found:
        return found
    if MODELS_DIR.is_dir():
        for d in sorted(MODELS_DIR.iterdir()):
            n = d.name.lower()
            if d.is_dir() and n.startswith("vosk-model") and (f"-{code}-" in n or n.endswith(f"-{code}")):
                found = inner(d)
                if found:
                    return found
    return None


class VoiceListener(QThread):
    heard = Signal(str)          # распознанная команда
    state = Signal(str)          # idle | listening | error
    error = Signal(str)
    debug = Signal(str)          # что сейчас слышит распознаватель (для статуса)

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.lang = cfg.get("lang", "ru")
        self._stop = False
        self._manual = False
        self.paused = False      # пока агент отвечает
        self.vlog = logging.getLogger("kozak.voice")

    def stop(self):
        self._stop = True

    def trigger(self):
        self._manual = True

    def _fail(self, msg):
        self.vlog.error(msg)
        self.error.emit(msg)
        self.state.emit("error")

    def _cmd_code(self, cmd_recs):
        return self.lang if self.lang in cmd_recs else next(iter(cmd_recs))

    def _download_model(self, code):
        """Первый запуск: скачивает и распаковывает маленькую модель Vosk в models/."""
        import zipfile
        url = MODEL_URLS[code]
        MODELS_DIR.mkdir(exist_ok=True)
        part = MODELS_DIR / (url.rsplit("/", 1)[1] + ".part")
        self.vlog.info("скачиваю модель %s: %s", code, url)
        self.error.emit(f"Скачиваю голосовую модель «{code}» (~50 МБ), это один раз…")
        try:
            with requests.get(url, stream=True, timeout=(10, 60)) as r:
                r.raise_for_status()
                total = int(r.headers.get("content-length", 0))
                done, last = 0, 0.0
                with open(part, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
                        done += len(chunk)
                        if total and time.time() - last > 1:
                            last = time.time()
                            self.debug.emit(f"скачиваю модель {code}: {done * 100 // total}%")
            self.debug.emit(f"распаковываю модель {code}…")
            with zipfile.ZipFile(part) as z:
                z.extractall(MODELS_DIR)
            self.vlog.info("модель %s скачана: %s", code, find_model_dir(code))
        except Exception as e:
            self.vlog.exception("не удалось скачать модель %s", code)
            self.error.emit(f"Не удалось скачать модель «{code}»: {e}. Скачай вручную с "
                            f"alphacephei.com/vosk/models и распакуй в models/{code}")
        finally:
            part.unlink(missing_ok=True)

    def run(self):
        try:
            self._run()
        except Exception:
            self.vlog.exception("голосовой поток упал")
            self.error.emit("Голосовой поток упал — подробности в папке logs/")
            self.state.emit("error")

    def _run(self):
        vlog = self.vlog
        try:
            import sounddevice as sd
            from vosk import Model, KaldiRecognizer, SetLogLevel
            SetLogLevel(-1)
        except Exception as e:
            vlog.exception("импорт sounddevice/vosk")
            self._fail(f"Голос недоступен (sounddevice/vosk): {e}")
            return

        if self.cfg.get("auto_download_models", True):
            for code in ("ru", "en"):
                if not find_model_dir(code):
                    self._download_model(code)

        wakes = [w.lower() for w in self.cfg["wake_words"]]
        models, cmd_recs, wake_recs = {}, {}, []
        for code in ("ru", "en"):
            d = find_model_dir(code)
            if not d:
                vlog.warning("модель %s не найдена в %s", code, MODELS_DIR)
                continue
            try:
                model = Model(str(d))
            except Exception as e:
                vlog.exception("не удалось загрузить модель %s (%s)", code, d)
                self.error.emit(f"Модель {code}: {e}")
                continue
            vlog.info("модель %s загружена: %s", code, d)
            models[code] = model
            cmd_recs[code] = KaldiRecognizer(model, 16000)
            words = []
            for w in WAKE_GRAMMAR[code]:
                try:
                    ok = model.vosk_model_find_word(w) > 0
                except Exception:
                    ok = True
                vlog.info("[%s] слово активации %r есть в словаре модели: %s", code, w, ok)
                if ok:
                    words.append(w)
            if words:
                gram = json.dumps(words + ["[unk]"], ensure_ascii=False)
                wake_recs.append((code, KaldiRecognizer(model, 16000, gram)))
                vlog.info("[%s] грамматика активации: %s", code, gram)
            else:
                vlog.warning("[%s] ни одного слова активации нет в словаре — работает только нечёткий поиск", code)

        if not cmd_recs:
            self._fail("Не найдены модели Vosk (папки models/ru и models/en)")
            return
        wake_code = "ru" if "ru" in models else next(iter(models))
        idle_rec = KaldiRecognizer(models[wake_code], 16000)   # полный словарь: нечёткий поиск + отладка

        timeout = float(self.cfg.get("command_timeout_sec", 10))
        dev = self.cfg.get("input_device")
        q = queue.Queue()
        flags = {"status": ""}

        def cb(indata, frames, t, status):
            if status:
                flags["status"] = str(status)
            q.put(bytes(indata))

        try:
            stream = sd.RawInputStream(samplerate=16000, blocksize=4000, dtype="int16",
                                       channels=1, callback=cb, device=dev)
        except Exception as e:
            vlog.exception("не удалось открыть микрофон (device=%r)", dev)
            self._fail(f"Микрофон: {e}")
            return
        vlog.info("микрофон открыт: device=%r, default=%s", dev, sd.default.device)

        def level(data):
            a = array.array("h")
            a.frombytes(data)
            if not a:
                return 0.0, 0
            return math.sqrt(sum(x * x for x in a) / len(a)), max(max(a), -min(a))

        def jtext(raw, key):
            try:
                return json.loads(raw).get(key, "")
            except Exception:
                return ""

        def reset_idle():
            idle_rec.Reset()
            for _, r in wake_recs:
                r.Reset()

        def drain():
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

        def accept(text):
            rest = strip_wake(text, wakes).strip()
            vlog.info("команда: %r (сырой текст: %r)", rest, text)
            if rest:
                self.heard.emit(rest)
                return True
            return False

        mode, deadline = "idle", 0.0
        cur_cmd = self._cmd_code(cmd_recs)
        ring = collections.deque(maxlen=6)       # последние ~1.5 сек звука
        last_txt = {}
        was_paused = False
        t_start = time.time()
        t_report, w_peak, w_rms, w_n, all_peak = t_start, 0, 0.0, 0, 0
        silence_warned = False

        with stream:
            self.state.emit("idle")
            vlog.info("слушаю; слова активации: %s", wakes)
            while not self._stop:
                try:
                    data = q.get(timeout=0.3)
                except queue.Empty:
                    continue
                now = time.time()
                rms, peak = level(data)
                w_peak = max(w_peak, peak)
                w_rms += rms
                w_n += 1
                all_peak = max(all_peak, peak)
                if now - t_report >= 5:
                    vlog.debug("mic: rms=%.0f peak=%d mode=%s paused=%s%s", w_rms / max(w_n, 1), w_peak,
                               mode, self.paused, (" status=" + flags["status"]) if flags["status"] else "")
                    flags["status"] = ""
                    t_report, w_peak, w_rms, w_n = now, 0, 0.0, 0
                if not silence_warned and now - t_start > 12 and all_peak < 40:
                    silence_warned = True
                    msg = ("Микрофон не даёт сигнала (тишина). Проверь устройство ввода в Windows "
                           "или задай input_device в config.json")
                    vlog.warning(msg)
                    self.error.emit(msg)

                if self.paused:
                    was_paused = True
                    ring.clear()
                    continue
                if was_paused:
                    was_paused = False
                    reset_idle()
                    cmd_recs[cur_cmd].Reset()

                if self._manual:
                    self._manual = False
                    vlog.info("ручной запуск (кнопка микрофона)")
                    cur_cmd = self._cmd_code(cmd_recs)
                    cmd_recs[cur_cmd].Reset()
                    reset_idle()
                    drain()
                    ring.clear()
                    mode = "command"
                    deadline = time.time() + timeout
                    self.state.emit("listening")
                    continue

                if mode == "idle":
                    ring.append(data)
                    hit = None
                    for code, wr in wake_recs:       # все декодеры должны получать звук непрерывно
                        if wr.AcceptWaveform(data):
                            txt = jtext(wr.Result(), "text")
                        else:
                            txt = jtext(wr.PartialResult(), "partial")
                        if txt and last_txt.get("w" + code) != txt:
                            last_txt["w" + code] = txt
                            vlog.debug("wake-грамматика[%s]: %r", code, txt)
                        if not hit and any(tok != "[unk]" for tok in txt.split()):
                            hit = (code, "grammar", txt)

                    if idle_rec.AcceptWaveform(data):
                        txt, final = jtext(idle_rec.Result(), "text"), True
                    else:
                        txt, final = jtext(idle_rec.PartialResult(), "partial"), False
                    if txt and last_txt.get("full") != txt:
                        last_txt["full"] = txt
                        vlog.log(logging.INFO if final else logging.DEBUG,
                                 "слышу%s: %r", " (итог)" if final else "", txt)
                        self.debug.emit(txt)
                    if not hit and txt and find_wake(txt, wakes) is not None:
                        hit = (wake_code, "full", txt)

                    if hit:
                        hcode, src, txt = hit
                        vlog.info("АКТИВАЦИЯ (%s / %s): %r", hcode, src, txt)
                        # Звук самого слова «козак» в распознаватель команды НЕ подмешиваем:
                        # из-за него слово склеивалось со следующим («который проводник»).
                        cur_cmd = self._cmd_code(cmd_recs)
                        cmd_recs[cur_cmd].Reset()
                        ring.clear()
                        reset_idle()
                        mode = "command"
                        deadline = time.time() + timeout
                        self.state.emit("listening")
                else:
                    cr = cmd_recs[cur_cmd]
                    if cr.AcceptWaveform(data):
                        if accept(jtext(cr.Result(), "text")):
                            mode = "idle"
                            reset_idle()
                            ring.clear()
                            self.state.emit("idle")
                            continue
                    else:
                        part = jtext(cr.PartialResult(), "partial")
                        if part and last_txt.get("cmd") != part:
                            last_txt["cmd"] = part
                            vlog.debug("команда (частично): %r", part)
                            self.debug.emit(part)
                            deadline = max(deadline, now + 3)
                    if time.time() > deadline:
                        vlog.info("таймаут: команда не прозвучала")
                        cr.Reset()
                        mode = "idle"
                        reset_idle()
                        ring.clear()
                        self.state.emit("idle")
        vlog.info("голосовой поток остановлен")


# ───────────────────────── UI ─────────────────────────

def render_html(text: str) -> str:
    text = strip_actions(text)
    parts = re.split(r"```(?:\w*)\n?(.*?)```", text, flags=re.S)
    out = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            out.append('<pre style="background-color:#050505;color:#C6FF3A;white-space:pre-wrap;'
                       'font-family:Consolas,monospace;font-size:12px;">'
                       + html.escape(wrap_long(part.rstrip(), 40)) + "</pre>")
        else:
            out.append(html.escape(wrap_long(part)).replace("\n", "<br>"))
    return "".join(out)


BUBBLE_STYLES = {
    "user": f"background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #CCFF2E, stop:1 {LIME_DARK});"
            "color:#000; border-radius:16px; padding:10px 13px;",
    "assistant": "background: rgba(255,255,255,24); color:#EEE; "
                 "border:1px solid rgba(255,255,255,34); border-radius:16px; padding:10px 13px;",
    "tool": f"background: rgba(180,255,26,22); color:{LIME}; font-family:Consolas,monospace; "
            "font-size:11px; border-radius:12px; padding:7px 10px;",
}


class Chat(QScrollArea):
    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setStyleSheet("QScrollArea{background:transparent;border:none;}"
                           "QScrollBar:vertical{background:transparent;width:6px;}"
                           f"QScrollBar::handle:vertical{{background:rgba(180,255,26,90);border-radius:3px;}}"
                           "QScrollBar::add-line,QScrollBar::sub-line{height:0;}")
        self.viewport().setAutoFillBackground(False)
        box = QWidget()
        box.setStyleSheet("background:transparent;")
        self.lay = QVBoxLayout(box)
        self.lay.setContentsMargins(4, 4, 8, 4)
        self.lay.setSpacing(8)
        self.lay.addStretch(1)
        self.setWidget(box)

    def add(self, role, html_text) -> QLabel:
        lab = QLabel(html_text)
        lab.setTextFormat(Qt.RichText)
        lab.setWordWrap(True)
        lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lab.setMaximumWidth(max(240, self.width() - 60))
        lab.setStyleSheet(BUBBLE_STYLES[role] + "font-size:13px;")
        row = QHBoxLayout()
        if role == "user":
            row.addStretch(1)
            row.addWidget(lab)
        else:
            row.addWidget(lab)
            row.addStretch(1)
        self.lay.insertLayout(self.lay.count() - 1, row)
        self.to_bottom()
        return lab

    def to_bottom(self):
        QTimer.singleShot(30, lambda: self.verticalScrollBar().setValue(
            self.verticalScrollBar().maximum()))


class InputBox(QPlainTextEdit):
    submitted = Signal()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter) and not (e.modifiers() & Qt.ShiftModifier):
            self.submitted.emit()
            return
        super().keyPressEvent(e)


class MicButton(QPushButton):
    def __init__(self):
        super().__init__("🎙")
        self.setFixedSize(52, 52)
        self.setCursor(QCursor(Qt.PointingHandCursor))
        self._pulse = False
        self._state = "idle"
        self._t = QTimer(self)
        self._t.timeout.connect(self._tick)
        self._t.start(450)
        self.set_state("idle")

    def _tick(self):
        if self._state == "listening":
            self._pulse = not self._pulse
            self._apply()

    def set_state(self, s):
        self._state = s
        self._apply()

    def _apply(self):
        if self._state == "listening":
            bw = 5 if self._pulse else 2
            self.setStyleSheet(
                f"QPushButton{{border-radius:26px;font-size:20px;color:#000;"
                f"background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #D4FF45,stop:1 {LIME_DARK});"
                f"border:{bw}px solid rgba(180,255,26,110);}}")
        elif self._state == "error":
            self.setStyleSheet("QPushButton{border-radius:26px;font-size:20px;color:#777;"
                               "background:rgba(255,255,255,14);border:1px solid #444;}")
        else:
            self.setStyleSheet(
                f"QPushButton{{border-radius:26px;font-size:20px;color:{LIME};"
                "background:rgba(255,255,255,16);"
                f"border:1.5px solid {LIME};}}"
                "QPushButton:hover{background:rgba(180,255,26,40);}")


class KoZak(QWidget):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.tools = Tools(self.cfg)
        self.history = []
        self.worker = None
        self._cancel = False
        self.cur_label = None
        self.cur_buf = ""
        self.iter = 0
        self._drag = None

        self.setWindowTitle("KoZak")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.resize(400, 760)
        self.setMinimumSize(340, 560)
        scr = QApplication.primaryScreen().availableGeometry()
        self.move(scr.right() - self.width() - 24, scr.top() + 40)

        self._build_ui()
        self._build_tray()
        self._load_models()
        self.chat.add("assistant", render_html(
            "Привет! Я KoZak. Скажи «КоЗак» и команду, нажми 🎙 или напиши задачу."))

        self.voice = VoiceListener(self.cfg)
        self.voice.heard.connect(self.on_voice)
        self.voice.state.connect(self.on_voice_state)
        self.voice.debug.connect(self.on_voice_debug)
        self.voice.error.connect(lambda m: self.chat.add("tool", html.escape(m)))
        self.voice.start()

    # --- интерфейс ---
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        title = QLabel("KoZak")
        title.setStyleSheet(f"color:{LIME};font-size:22px;font-weight:800;letter-spacing:1px;")
        self.status = QLabel("● слушаю «КоЗак»")
        self.status.setStyleSheet("color:rgba(255,255,255,150);font-size:11px;")
        top.addWidget(title)
        top.addSpacing(8)
        top.addWidget(self.status, 1)
        for txt, fn in (("📁", self.open_logs), ("—", self.hide), ("✕", self.quit_app)):
            b = QPushButton(txt)
            b.setToolTip({"📁": "Открыть папку логов"}.get(txt, ""))
            b.setFixedSize(28, 28)
            b.setCursor(QCursor(Qt.PointingHandCursor))
            b.setStyleSheet("QPushButton{color:#ccc;background:rgba(255,255,255,18);"
                            "border-radius:14px;border:none;}"
                            f"QPushButton:hover{{background:{LIME};color:#000;}}")
            b.clicked.connect(fn)
            top.addWidget(b)
        root.addLayout(top)

        bar = QHBoxLayout()
        self.model_box = QComboBox()
        self.model_box.setStyleSheet(
            "QComboBox{color:#eee;background:rgba(255,255,255,18);border:1px solid rgba(255,255,255,34);"
            "border-radius:10px;padding:5px 10px;}"
            "QComboBox QAbstractItemView{background:#0b0b0b;color:#eee;"
            f"selection-background-color:{LIME_DARK};selection-color:#000;}}")
        self.model_box.currentTextChanged.connect(self._model_changed)
        self.lang_btn = QPushButton(self.cfg["lang"].upper())
        self.lang_btn.setFixedSize(46, 30)
        self.lang_btn.setCursor(QCursor(Qt.PointingHandCursor))
        self.lang_btn.setToolTip("Язык голосовых команд")
        self.lang_btn.setStyleSheet(
            f"QPushButton{{color:{LIME};background:rgba(255,255,255,18);"
            f"border:1px solid {LIME};border-radius:10px;font-weight:700;}}"
            "QPushButton:hover{background:rgba(180,255,26,40);}")
        self.lang_btn.clicked.connect(self._toggle_lang)
        bar.addWidget(self.model_box, 1)
        bar.addWidget(self.lang_btn)
        root.addLayout(bar)

        self.chat = Chat()
        root.addWidget(self.chat, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.input = InputBox()
        self.input.setPlaceholderText("Задача для KoZak…  (Enter — отправить)")
        self.input.setFixedHeight(58)
        self.input.setStyleSheet(
            "QPlainTextEdit{color:#fff;background:rgba(255,255,255,18);"
            "border:1px solid rgba(255,255,255,40);border-radius:16px;padding:8px 12px;font-size:13px;}"
            f"QPlainTextEdit:focus{{border:1px solid {LIME};}}")
        self.input.submitted.connect(self.on_send)
        send = QPushButton("➤")
        send.setFixedSize(46, 46)
        send.setCursor(QCursor(Qt.PointingHandCursor))
        send.setStyleSheet(
            f"QPushButton{{color:#000;font-size:18px;border:none;border-radius:23px;"
            f"background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #D4FF45,stop:1 {LIME_DARK});}}"
            "QPushButton:hover{background:#E2FF73;}")
        send.clicked.connect(self.on_send)
        self.mic = MicButton()
        self.mic.clicked.connect(lambda: self.voice.trigger())
        bottom.addWidget(self.mic)
        bottom.addWidget(self.input, 1)
        bottom.addWidget(send)
        root.addLayout(bottom)

        grip_row = QHBoxLayout()
        grip_row.addStretch(1)
        grip_row.addWidget(QSizeGrip(self))
        root.addLayout(grip_row)

    def _build_tray(self):
        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        pm = QPixmap(32, 32)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor(LIME))
        p.setPen(Qt.NoPen)
        p.drawEllipse(3, 3, 26, 26)
        p.end()
        self.tray = QSystemTrayIcon(QIcon(pm), self)
        m = QMenu()
        m.addAction("Показать", self.show_front)
        m.addAction("Папка логов", self.open_logs)
        m.addAction("Выход", self.quit_app)
        self.tray.setContextMenu(m)
        self.tray.activated.connect(lambda r: self.show_front()
                                    if r == QSystemTrayIcon.Trigger else None)
        self.tray.show()

    def show_front(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def quit_app(self):
        log.info("выход")
        self.voice.stop()
        if self.worker:
            self.worker.stop()
        QApplication.quit()

    def closeEvent(self, e):
        if self.tray:
            e.ignore()
            self.hide()
        else:
            self.quit_app()

    # --- рисование «стеклянного» корпуса ---
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(r, 30, 30)
        g = QLinearGradient(0, 0, 0, r.height())
        g.setColorAt(0.0, QColor(22, 26, 14, 236))
        g.setColorAt(0.55, QColor(6, 6, 6, 230))
        g.setColorAt(1.0, QColor(12, 28, 0, 236))
        p.fillPath(path, g)
        glow = QRadialGradient(r.width() * 0.5, r.height() * 1.02, r.width() * 0.85)
        glow.setColorAt(0, QColor(180, 255, 26, 70))
        glow.setColorAt(1, QColor(180, 255, 26, 0))
        p.fillPath(path, glow)
        hi = QLinearGradient(0, 0, 0, 90)
        hi.setColorAt(0, QColor(255, 255, 255, 26))
        hi.setColorAt(1, QColor(255, 255, 255, 0))
        p.fillPath(path, hi)
        p.setPen(QPen(QColor(255, 255, 255, 46), 1))
        p.drawPath(path)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and e.position().y() < 56:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, _):
        self._drag = None

    # --- модели Ollama ---
    def _load_models(self):
        names = []
        try:
            r = requests.get(f"{self.cfg['host']}/api/tags", timeout=3)
            names = [m["name"] for m in r.json().get("models", [])]
        except Exception:
            pass
        if not names:
            self.chat.add("tool", "Ollama не отвечает на " + html.escape(self.cfg["host"])
                          + ". Запусти `ollama serve`.")
            if self.cfg["model"]:
                names = [self.cfg["model"]]
        self.model_box.blockSignals(True)
        self.model_box.addItems(names)
        if self.cfg["model"] in names:
            self.model_box.setCurrentText(self.cfg["model"])
        elif names:
            self.cfg["model"] = names[0]
        self.model_box.blockSignals(False)

    def _model_changed(self, name):
        self.cfg["model"] = name
        save_config(self.cfg)

    def _toggle_lang(self):
        self.cfg["lang"] = "en" if self.cfg["lang"] == "ru" else "ru"
        self.voice.lang = self.cfg["lang"]
        self.lang_btn.setText(self.cfg["lang"].upper())
        save_config(self.cfg)

    # --- голос ---
    def on_voice_state(self, s):
        self.mic.set_state(s)
        if s == "listening":
            self.status.setText("● говорите…")
            self.show_front()
        elif s == "error":
            self.status.setText("● голос недоступен")
        else:
            self.status.setText("● слушаю «КоЗак»")

    def on_voice_debug(self, txt):
        self.status.setText("● слышу: " + txt[-30:])

    def open_logs(self):
        LOG_DIR.mkdir(exist_ok=True)
        log.info("открываю папку логов")
        self.tools.t_open_path(str(LOG_DIR))

    def on_voice(self, text):
        log.info("голос → запрос: %r", text)
        self.show_front()
        if is_stop(text):
            self.cancel()
            return
        if self.worker and self.worker.isRunning():
            self.chat.add("tool", "Занят, повтори позже: " + html.escape(text))
            return
        self.submit(text)

    # --- агент ---
    def cancel(self):
        if self.worker and self.worker.isRunning():
            log.info("отмена пользователем")
            self._cancel = True
            self.worker.stop()
            self.chat.add("tool", "⏹ остановлено")
        else:
            log.info("«стоп» без активной задачи")

    def on_send(self):
        text = self.input.toPlainText().strip()
        if not text:
            return
        if is_stop(text):
            self.input.clear()
            self.cancel()
            return
        if self.worker and self.worker.isRunning():
            return
        self.input.clear()
        self.submit(text)

    def submit(self, text):
        if not self.cfg["model"]:
            self.chat.add("tool", "Модель Ollama не выбрана.")
            return
        self.iter = 0
        self.chat.add("user", html.escape(text).replace("\n", "<br>"))
        self.history.append({"role": "user", "content": text})
        self.history = self.history[-12:]
        log.info("запрос пользователя: %r", text)
        quick = quick_intent(text)
        if quick:
            tool, args, n = quick
            log.info("быстрая команда без модели: %s %s ×%d", tool, args, n)
            results = [self.tools.run(tool, args) for _ in range(n)]
            if tool == "now":
                self.chat.add("assistant", html.escape(results[0]))
                self.history.append({"role": "assistant", "content": results[0]})
            else:
                shown = results[0] + (f"\n(×{n})" if n > 1 else "")
                self.chat.add("tool", "⚙ " + html.escape(wrap_long(shown)).replace("\n", "<br>"))
                # в историю — только нейтральное «Готово.», иначе маленькая модель копирует пометки
                self.history.append({"role": "assistant", "content": "Готово."})
            return
        self.start_agent()

    def start_agent(self):
        log.info("запрос к Ollama: модель=%s, сообщений=%d", self.cfg["model"], len(self.history))
        self.status.setText("● думаю…")
        self.cur_buf = ""
        self.cur_label = self.chat.add("assistant", "…")
        msgs = [{"role": "system", "content": build_system_prompt(self.cfg)}] + self.history
        self.worker = AgentWorker(self.cfg["host"], self.cfg["model"], msgs)
        self.worker.token.connect(self.on_token)
        self.worker.finished_ok.connect(self.on_done)
        self.worker.failed.connect(self.on_fail)
        self.worker.start()

    def on_token(self, t):
        self.cur_buf += t
        self.cur_label.setText(render_html(self.cur_buf))
        self.chat.to_bottom()

    def on_fail(self, msg):
        log.error("ошибка агента: %s", msg)
        self.cur_label.setText(html.escape(msg))
        self._idle()

    def _idle(self):
        self.voice.paused = False
        self.status.setText("● слушаю «КоЗак»")

    def on_done(self):
        text = self.cur_buf
        if self._cancel:
            self._cancel = False
            log.info("ответ отброшен из-за отмены")
            self.history.append({"role": "assistant", "content": "Остановлено."})
            self._idle()
            return
        acts = parse_actions(text)
        log.info("ответ модели (%d симв.), действий: %d\n%s", len(text), len(acts), text[:2000])
        if not acts or self.iter >= 5:
            self.history.append({"role": "assistant", "content": text})
            self._idle()
            return
        self.iter += 1
        results = []
        for tool, args in acts:
            if Tools.needs_confirm(tool):
                desc = json.dumps(args, ensure_ascii=False)[:600]
                ok = QMessageBox.question(
                    self, "KoZak — подтверждение",
                    f"Выполнить {tool}?\n\n{desc}") == QMessageBox.Yes
                if not ok:
                    results.append(f"{tool}: отклонено пользователем")
                    continue
            res = self.tools.run(tool, args)
            results.append(f"{tool}: {res}")
        joined = "\n".join(results)
        self.chat.add("tool", html.escape(wrap_long(joined[:700])).replace("\n", "<br>"))
        if any(t in FEEDBACK_TOOLS for t, _ in acts):
            self.history.append({"role": "assistant", "content": text})
            self.history.append({"role": "user", "content": "TOOL RESULTS:\n" + joined})
            self.start_agent()
        else:
            self.history.append({"role": "assistant", "content": "Готово."})
            self._idle()


def main():
    setup_logging()
    log_environment(load_config())
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    w = KoZak()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()