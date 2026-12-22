"""
Jay - a voice assistant for Windows that works offline and online.

  python jay.py                    run in the background with a tray icon
  python jay.py --text             type commands instead of speaking (for testing)
  python jay.py --setup-email      connect an email account (read-only)
  python jay.py --forget-email     disconnect email and delete the saved password
  python jay.py --install-startup  start Jay whenever you sign in to Windows
  python jay.py --remove-startup   undo that
  python jay.py --download-model   fetch the offline speech model (once)
  python jay.py --list-mics        show microphones, for "microphone" in config.json
"""
import ctypes
import datetime as dt
import email
import email.policy
import getpass
import html
import imaplib
import json
import logging
import logging.handlers
import os
import queue
import re
import socket
import string
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from rapidfuzz import fuzz, process

# Under pythonw there is no console, and some libraries crash writing to None.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

HOME = Path.home()
DATA = Path(os.environ.get("APPDATA", HOME / ".config")) / "Jay"
DATA.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA / "config.json"
LOG_FILE = DATA / "jay.log"
RATE = 16000
MODEL_NAME = "vosk-model-small-en-us-0.15"
NO_WINDOW = 0x08000000

log = logging.getLogger("jay")

DEFAULTS = {
    "mode": "auto",                 # auto | online | offline
    "wake_words": ["jay", "j"],     # add words here if Jay mishears its name
    "speech_language": "en-US",     # used by online recognition only
    "microphone": None,             # None = Windows default; or a number from --list-mics
    "shutdown_delay_seconds": 15,
    "search_folders": [],           # empty = your user folder plus other fixed drives
    "email_address": "",
    "imap_host": "",
}


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text("utf-8")))
        except ValueError:
            log.error("config.json is not valid JSON; using the defaults")
            return cfg
    else:
        save_config(cfg)
    return cfg


def save_config(cfg):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), "utf-8")


# ------------------------------------------------------------ text helpers

NUMBERS = {w: i for i, w in enumerate(
    "one two three four five six seven eight nine ten".split(), 1)}
NUMBERS.update({w: i for i, w in enumerate(
    "first second third fourth fifth".split(), 1)})
NUMBERS.update({"to": 2, "too": 2, "for": 4})     # common mishearings
NUM = r"(\d+|" + "|".join(NUMBERS) + r")"


def to_number(word):
    return int(word) if word.isdigit() else NUMBERS[word.lower()]


def normal(name):
    """'Budget_Report-2026.PDF' -> 'budget report 2026 pdf'"""
    name = re.sub(r"\bdot\b", " ", name.lower())
    return " ".join(re.sub(r"[^\w]|_", " ", name).split())


def score(query, name):
    """How well a spoken name matches a real one, 0-100 (both normalised)."""
    if query == name or query.replace(" ", "") == name.replace(" ", ""):
        return 100
    words = name.split()
    if all(any(w.startswith(q) for w in words) for q in query.split()):
        return max(80, 96 - (len(name) - len(query)) * 0.4)
    return fuzz.ratio(query, name) * 0.95


def spoken_punctuation(text):
    for said, mark in ((r"\s*\bnew line\b\s*", "\n"), (r"\s*\bfull stop\b", "."),
                       (r"\s*\bcomma\b", ","), (r"\s*\bquestion mark\b", "?"),
                       (r"\s*\bexclamation mark\b", "!")):
        text = re.sub(said, mark, text, flags=re.I)
    return text


# ------------------------------------------------------------ Windows access

class Windows:
    """Everything that touches the operating system."""

    BROWSERS = {"chrome", "msedge", "firefox", "brave", "opera", "vivaldi"}
    TABBED = BROWSERS | {"notepad"}
    FOLDER_KEYS = {
        "desktop": "Desktop", "documents": "Personal", "pictures": "My Pictures",
        "music": "My Music", "videos": "My Video",
        "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    }

    def known_folders(self):
        import winreg
        found = {"home": HOME}
        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            for name, value in self.FOLDER_KEYS.items():
                try:
                    path = os.path.expandvars(winreg.QueryValueEx(k, value)[0])
                except OSError:
                    path = str(HOME / name.capitalize())
                found[name] = Path(path)
        return found

    def fixed_drives(self):
        """Fixed drives other than the Windows one."""
        system = os.environ.get("SystemDrive", "C:")[0].upper()
        return [f"{d}:\\" for d in string.ascii_uppercase if d != system
                and ctypes.windll.kernel32.GetDriveTypeW(f"{d}:\\") == 3]

    def start_apps(self):
        """Every launchable app in the Start menu, Store apps included."""
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
             "Get-StartApps | ConvertTo-Json -Compress"],
            capture_output=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW, timeout=60).stdout.strip()
        items = json.loads(out) if out else []
        items = [items] if isinstance(items, dict) else items
        return {i["Name"]: i["AppID"] for i in items}

    def installed_programs(self):
        import winreg
        path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
        names = set()
        for hive, view in ((winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
                           (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
                           (winreg.HKEY_CURRENT_USER, 0)):
            try:
                root = winreg.OpenKey(hive, path, 0, winreg.KEY_READ | view)
            except OSError:
                continue
            with root:
                for i in range(winreg.QueryInfoKey(root)[0]):
                    try:
                        with winreg.OpenKey(root, winreg.EnumKey(root, i)) as k:
                            names.add(winreg.QueryValueEx(k, "DisplayName")[0].strip())
                    except OSError:
                        pass
        return names

    def launch_app(self, app_id):
        subprocess.Popen(["explorer.exe", "shell:AppsFolder\\" + app_id])

    def open_path(self, path):
        os.startfile(str(path))

    def open_url(self, url):
        webbrowser.open(url)

    # --- keyboard
    def type(self, text):
        from pynput.keyboard import Controller
        Controller().type(text)

    def press(self, *names):
        from pynput.keyboard import Controller, Key
        kb = Controller()
        keys = [getattr(Key, n) if len(n) > 1 else n for n in names]
        for k in keys:
            kb.press(k)
        for k in reversed(keys):
            kb.release(k)

    def foreground_process(self):
        import psutil
        import win32gui
        import win32process
        pid = win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())[1]
        try:
            return Path(psutil.Process(pid).name()).stem.lower()
        except (psutil.Error, ValueError):
            return ""

    def _clipboard(self, new_text=None):
        """Return the clipboard's text, or replace it if new_text is given."""
        import win32clipboard as cb
        for attempt in range(10):       # another program may be holding it briefly
            try:
                cb.OpenClipboard()
                break
            except cb.error:
                if attempt == 9:
                    raise
                time.sleep(0.05)
        try:
            if new_text is not None:
                cb.EmptyClipboard()
                cb.SetClipboardText(new_text, cb.CF_UNICODETEXT)
            elif cb.IsClipboardFormatAvailable(cb.CF_UNICODETEXT):
                return cb.GetClipboardData(cb.CF_UNICODETEXT)
            return ""
        finally:
            cb.CloseClipboard()

    def copy_text(self, everything):
        """Text of the window in front (or just the selection), via copy."""
        import win32clipboard as cb
        old, before = self._clipboard(), cb.GetClipboardSequenceNumber()
        if everything:
            self.press("ctrl", "a")
            time.sleep(0.3)
        self.press("ctrl", "c")
        deadline = time.time() + 3
        while cb.GetClipboardSequenceNumber() == before and time.time() < deadline:
            time.sleep(0.05)
        copied = cb.GetClipboardSequenceNumber() != before
        if everything:
            self.press("right")         # drop the selection so typing can't replace it
        if not copied:
            return ""
        time.sleep(0.2)
        text = self._clipboard()
        if old:
            self._clipboard(old)
        return text

    # --- windows
    def list_windows(self):
        """[(handle, title, process name)] for visible top-level windows."""
        import psutil
        import win32gui
        import win32process
        found = []

        def visit(hwnd, _):
            title = win32gui.GetWindowText(hwnd)
            if win32gui.IsWindowVisible(hwnd) and title and title != "Program Manager":
                try:
                    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
                    found.append((hwnd, title, Path(psutil.Process(pid).name()).stem.lower()))
                except psutil.Error:
                    pass
        win32gui.EnumWindows(visit, None)
        return found

    def close_window(self, hwnd):
        """Same as clicking the X, so apps can still offer to save."""
        import win32con
        import win32gui
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)

    def close_tab(self, hwnd):
        """Close only the tab in front. Does nothing if the window can't be focused."""
        import win32con
        import win32gui
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        self.press("alt")       # Windows only allows a focus change after key input
        try:
            win32gui.SetForegroundWindow(hwnd)
        except win32gui.error:
            pass
        time.sleep(0.3)
        if win32gui.GetForegroundWindow() != hwnd:
            return False
        self.press("ctrl", "w")
        return True

    # --- power. No /f flag and a zero delay, so apps are not forced shut
    # (shutdown.exe silently forces them whenever its delay is above zero).
    def power(self, action):
        flag = {"shut down": "/s", "restart": "/r"}[action]
        subprocess.run(["shutdown", flag, "/t", "0"], creationflags=NO_WINDOW)

    def lock(self):
        ctypes.windll.user32.LockWorkStation()

    # --- start with Windows
    def set_startup(self, enabled):
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                exe = Path(sys.executable).with_name("pythonw.exe")
                winreg.SetValueEx(k, "JayAssistant", 0, winreg.REG_SZ,
                                  f'"{exe}" "{Path(__file__).resolve()}"')
            else:
                try:
                    winreg.DeleteValue(k, "JayAssistant")
                except FileNotFoundError:
                    pass


# ------------------------------------------------------------ files

class FileIndex:
    """In-memory list of file and folder names, rebuilt in the background."""

    SKIP = {"appdata", "node_modules", "__pycache__", "$recycle.bin", "venv",
            "system volume information", "windows", "program files", "program files (x86)"}

    def __init__(self, roots):
        self.roots, self.names, self.paths, self.ready = roots, [], [], False

    def build(self):
        names, paths = [], []
        for root in self.roots:
            for folder, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs
                           if not d.startswith(".") and d.lower() not in self.SKIP]
                for n in dirs + files:
                    names.append(normal(n))
                    paths.append(os.path.join(folder, n))
        self.names, self.paths, self.ready = names, paths, True
        log.info("Indexed %d files and folders", len(paths))

    def find(self, query, kind=None, limit=5):
        query, names, paths = normal(query), self.names, self.paths
        if not query:
            return []
        words = query.split()
        hits = [i for i, n in enumerate(names) if all(w in n for w in words)]
        if not hits:
            hits = [m[2] for m in process.extract(
                query, names, scorer=fuzz.ratio, score_cutoff=75, limit=30)]

        def rank(i):
            stem = normal(Path(paths[i]).stem)
            return max(score(query, stem), score(query, names[i]))
        hits.sort(key=rank, reverse=True)
        result = []
        for i in hits[:300]:
            p = Path(paths[i])
            if p.exists() and (kind is None or p.is_dir() == (kind == "folder")):
                result.append(p)
                if len(result) == limit:
                    break
        return result


# ------------------------------------------------------------ email (read-only)

class Mail:
    HOSTS = {"gmail.com": "imap.gmail.com", "googlemail.com": "imap.gmail.com",
             "yahoo.com": "imap.mail.yahoo.com", "icloud.com": "imap.mail.me.com"}

    def __init__(self, cfg):
        self.cfg = cfg

    @property
    def configured(self):
        return bool(self.cfg["email_address"] and self.cfg["imap_host"])

    def _open(self):
        import keyring
        password = keyring.get_password("JayAssistant", self.cfg["email_address"])
        if not password:
            raise RuntimeError("no saved email password")
        box = imaplib.IMAP4_SSL(self.cfg["imap_host"], timeout=20)
        box.login(self.cfg["email_address"], password)
        box.select("INBOX", readonly=True)      # Jay can never alter or delete mail
        return box

    def search(self, sender=None, limit=5):
        """(total found, newest messages). Unread mail, or mail from one sender."""
        if sender:
            criteria = ["FROM", '"%s"' % re.sub(r"[^A-Za-z0-9 .@_-]", "", sender)]
        else:
            criteria = ["UNSEEN"]
        box = self._open()
        try:
            ids = box.uid("SEARCH", None, *criteria)[1][0].split()
            messages = []
            for uid in reversed(ids[-limit:]):
                m = self._fetch(box, uid, "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)]")
                who = email.utils.parseaddr(str(m["from"] or ""))
                messages.append({"uid": uid, "from": who[0] or who[1] or "unknown sender",
                                 "subject": str(m["subject"] or "no subject")})
            return len(ids), messages
        finally:
            box.logout()

    def body(self, uid):
        box = self._open()
        try:
            return self.to_text(self._fetch(box, uid, "BODY.PEEK[]<0.300000>"))
        finally:
            box.logout()

    @staticmethod
    def _fetch(box, uid, part):
        data = box.uid("FETCH", uid, f"({part})")[1]
        raw = next(d[1] for d in data if isinstance(d, tuple))
        return email.message_from_bytes(raw, policy=email.policy.default)

    @staticmethod
    def to_text(message):
        part = message.get_body(preferencelist=("plain", "html"))
        if part is None:
            return ""
        try:
            text = part.get_content()
        except (LookupError, ValueError):
            text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
        if part.get_content_type() == "text/html":
            text = re.sub(r"(?is)<(style|script|head).*?</\1>", " ", text)
            text = html.unescape(re.sub(r"<[^>]+>", " ", text))
        return " ".join(re.sub(r"https?://\S+", "", text).split())


# ------------------------------------------------------------ the assistant

SITES = {"youtube": "https://www.youtube.com", "gmail": "https://mail.google.com",
         "google": "https://www.google.com", "facebook": "https://www.facebook.com",
         "whatsapp": "https://web.whatsapp.com", "twitter": "https://x.com",
         "instagram": "https://www.instagram.com", "linkedin": "https://www.linkedin.com",
         "github": "https://github.com", "wikipedia": "https://en.wikipedia.org",
         "outlook": "https://outlook.live.com"}

# Opening one of these runs code, so Jay asks first when it came from a file search.
RUNS_CODE = {".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".msi", ".py", ".pyw",
             ".scr", ".com", ".reg", ".jar", ".wsf", ".hta", ".lnk"}

KEYS = {"enter": "enter", "return": "enter", "tab": "tab", "escape": "esc", "space": "space",
        "backspace": "backspace", "delete": "delete", "home": "home", "end": "end",
        "up": "up", "down": "down", "left": "left", "right": "right",
        "page up": "page_up", "page down": "page_down",
        "control": "ctrl", "ctrl": "ctrl", "alt": "alt", "shift": "shift", "windows": "cmd",
        **{f"f{i}": f"f{i}" for i in range(1, 13)}}

SHORTCUTS = {"copy": "ctrl c", "paste": "ctrl v", "cut": "ctrl x", "undo": "ctrl z",
             "save": "ctrl s", "save file": "ctrl s", "select all": "ctrl a",
             "new tab": "ctrl t", "close tab": "ctrl w", "next tab": "ctrl tab",
             "go back": "alt left", "go forward": "alt right", "refresh": "f5",
             "scroll down": "page_down", "scroll up": "page_up"}


class Jay:
    def __init__(self, cfg, system, say):
        self.cfg, self.sys, self.say = cfg, system, say
        self.mail = Mail(cfg)
        self.folders = {"home": HOME}
        self.apps = {}
        self.index = FileIndex([])
        self.results = []           # last file search, for "open number two"
        self.messages = []          # last email list, for "read email two"
        self.pending = None         # (action, expiry) waiting for a yes
        self.timer = None           # shutdown countdown
        self.dictating = False
        self.paused = False
        self.on_quit = lambda: None
        self._net = (0, False)

        opener = r"^(?:open|launch|start|run)\s+"
        the = r"(?:the |my |a |an )?"
        self.commands = [(re.compile(p, re.I), f) for p, f in [
            (r"^(?:type|write)\s+(.+)$", self.type_text),
            (r"^(?:start dictation|start typing|take dictation)$", self.start_dictation),
            (r"^(?:stop dictation|stop typing)$", self.stop_dictation),
            (r"^(?:cancel|stop|never ?mind|abort)(?: (?:the )?(?:shut ?down|restart))?$", self.cancel),
            (r"^(shut ?down|turn off|power off|restart|reboot)(?: (?:the |my |this )?(?:pc|computer|laptop|desktop|system|machine))?(?: now)?$", self.power),
            (r"^lock(?: (?:the |my |this )?(?:pc|computer|laptop|screen|desktop))?$", self.lock),
            (r"^(?:go|switch to|use|be)\s*(online|offline|auto|automatic)(?: mode)?$", self.set_mode),
            (r"^(?:what mode are you in|are you (?:online|offline))$", self.tell_mode),
            (r"^(?:stop listening|go to sleep|pause)$", self.pause),
            (r"^(?:quit|exit|goodbye|good bye)(?: jay)?$", self.quit),
            (r"^(?:what can you do|help)$", self.help),
            (r"^(?:what(?:'s| is) the time|what time is it|tell me the time)(?: now)?$", self.tell_time),
            (r"^(?:what(?:'s| is) (?:the |today's )?date(?: today)?|what day is it(?: today)?)$", self.tell_date),
            # email
            (r"^(?:check|read|show)(?: me)?(?: my)?(?: new| unread| latest)? e-?mails?$|^(?:do i have|any)(?: any)?(?: new| unread)? e-?mails?$", self.check_email),
            (r"^(?:check|read|show|find|search)?(?: my| for| any)*\s*e-?mails? from (.+)$", self.email_from),
            (r"^(?:read|open)(?: the)? e-?mail(?: number)? " + NUM + "$", self.read_email),
            (r"^(?:read|open)(?: the)? " + NUM + r" e-?mail$", self.read_email),
            # reading aloud
            (r"^read(?: me| out)?(?: the| my)? (?:selection|selected text|highlighted text|what i(?:'ve| have)? (?:selected|highlighted))(?: to me| aloud| out loud| out| for me)*$", self.read_selection),
            (r"^read(?: me| out)? (?:(?:this|it|that|everything|all|all of it|all of this)|(?:(?:everything|all)(?: of| on| in)? )?(?:this|the|that)(?: whole| entire| full)? (?:page|web ?page|website|site|screen|document|file|article|text|results?|search results))(?: that is there| that's there| there| here| on (?:this|the) (?:page|screen))?(?: to me| aloud| out loud| out| for me)*$", self.read_page),
            # programs and files
            (r"^(?:list|show|what are)(?: me)?(?: all)?(?: my| the)?(?: installed)? (?:programs|apps|applications)(?: installed)?$", self.list_programs),
            (r"^(?:is|do i have) (.+?) installed$", self.is_installed),
            (r"^(?:list|show|what(?:'s| is| are)(?: the files)? in)(?: the)?(?: files in)?(?: my| the)? (.+?)(?: folder)?$", self.list_folder),
            (r"^(?:find|search for|look for|locate)(?: my| the| a)? (?:(file|folder|document)s?)(?: called| named)? (.+)$", self.find_kind),
            (r"^(?:search my files for|find|locate|where is my) (?:my |the )?(.+?)(?: file)?$", self.find_any),
            (opener + r"(?:the )?(?:number |result )?" + NUM + r"(?: one| result)?$", self.open_result),
            (opener + the + r"(file|folder|document)(?: called| named)? (.+)$", self.open_kind),
            (opener + the + r"(.+?) (file|folder|document)$", self.open_kind_after),
            # shortcuts come before "close"
            (r"^(" + "|".join(sorted(SHORTCUTS, key=len, reverse=True)) + r")(?: (?:it|that|this|the page))?$", self.shortcut),
            (r"^press (.+)$", self.press),
            (r"^close (?:this|it|(?:the )?window|(?:this|the current) (?:window|file|app))$", self.close_current),
            (r"^(?:close|exit) " + the + r"(?:file |document |app |window )?(.+?)(?: file| document| app| window| folder)?$", self.close),
            # web
            (r"^(?:search youtube for|play) (.+?)(?: on youtube)?$", self.youtube),
            (r"^search (?:for )?(.+) on youtube$", self.youtube),
            (r"^(?:search(?: the (?:web|internet))?(?: online)?(?: for)?|google|look up|browse(?: (?:the )?(?:web|internet))?(?: for)?) (.+)$", self.web_search),
            (r"^(?:go to|visit|browse to) (.+)$", self.go_to),
            (opener + the + r"(.+)$", self.open_anything),
            (r"^(?:who|what)(?: is|'s| are| was| were) (.+)$|^tell me about (.+)$", self.look_up),
            (r"^((?:how|when|where|why|which|who|what)\b.+)$", self.web_search),
        ]]

    # --- startup and refresh
    def load(self):
        """Read folders and apps, and index files. Runs in the background."""
        while True:
            try:
                self.folders = self.sys.known_folders()
                self.apps = self.sys.start_apps()
                log.info("Found %d apps", len(self.apps))
            except Exception:
                log.exception("Could not list apps or folders")
            try:
                self.index.roots = self.cfg["search_folders"] or [
                    str(HOME), *self.sys.fixed_drives()]
                self.index.build()
            except Exception:
                log.exception("Could not index files")
            time.sleep(1800)

    # --- online or offline
    def online(self):
        if self.cfg["mode"] == "offline":
            return False
        checked, up = self._net
        if time.time() - checked > 20:
            try:
                socket.create_connection(("www.google.com", 443), timeout=2).close()
                up = True
            except OSError:
                up = False
            self._net = (time.time(), up)
        return up

    def need_net(self):
        if self.online():
            return True
        self.say("I'm in offline mode. Say, go online, first." if self.cfg["mode"] == "offline"
                 else "There's no internet connection right now.")
        return False

    # --- understanding a command
    def handle(self, text):
        text = text.strip().rstrip(".?!").strip()
        text = re.sub(r"^(?:(?:please|can you|could you|would you|will you)\s+)+", "", text, flags=re.I)
        if not re.match(r"(?:type|write)\b", text, re.I):
            text = re.sub(r"\s+please$", "", text, flags=re.I)
        if not text:
            return
        if self.pending:
            action, expires = self.pending
            self.pending = None
            if time.time() < expires:
                if re.fullmatch(r"(yes|yeah|yep|sure|confirm|do it|go ahead)( please| jay)?", text, re.I):
                    return self._run(action)
                if re.fullmatch(r"(no|nope|don't|do not|no thanks)( jay)?", text, re.I):
                    return self.say("Okay, I won't.")
        for pattern, action in self.commands:
            m = pattern.match(text)
            if m:
                log.info("Command: %s", action.__name__)
                return self._run(action, *[g for g in m.groups() if g is not None])
        log.info("Not understood: %s", text)
        self.say("Sorry, I don't know how to do that. Say help for ideas.")

    def _run(self, action, *args):
        try:
            action(*args)
        except Exception:
            log.exception("%s failed", getattr(action, "__name__", "action"))
            self.say("Sorry, that didn't work. The details are in my log.")

    def ask(self, question, action):
        self.say(question)
        self.pending = (action, time.time() + 15)

    # --- typing
    def type_text(self, text):
        self.sys.type(spoken_punctuation(text))

    def start_dictation(self):
        self.say("Go ahead. Say stop dictation when you're done.")
        self.dictating = True

    def stop_dictation(self):
        self.dictating = False
        self.say("Dictation stopped.")

    def shortcut(self, name):
        self.sys.press(*SHORTCUTS[name.lower()].split())

    def press(self, spoken):
        rest, keys = spoken.lower().replace(" plus ", " ").strip(), []
        while rest:
            for name in sorted(KEYS, key=len, reverse=True):
                if rest == name or rest.startswith(name + " "):
                    keys.append(KEYS[name])
                    rest = rest[len(name):].strip()
                    break
            else:
                word, _, rest = rest.partition(" ")
                if word == "key":
                    continue
                if len(word) != 1:
                    return self.say(f"I don't know the key {word}.")
                keys.append(word)
        if keys:
            self.sys.press(*keys)

    # --- power
    def power(self, what):
        action = "restart" if what.lower() in ("restart", "reboot") else "shut down"
        self.ask(f"Do you want me to {action} the computer?", lambda: self._countdown(action))

    def _countdown(self, action):
        self.cancel(quiet=True)
        delay = self.cfg["shutdown_delay_seconds"]
        self.say(f"Okay. I'll {action} in {delay} seconds. Say, Jay cancel, to stop me.")
        self.timer = threading.Timer(delay, self.sys.power, [action])
        self.timer.daemon = True
        self.timer.start()

    def cancel(self, quiet=False):
        active = self.timer is not None and self.timer.is_alive()
        if active:
            self.timer.cancel()
        self.timer, self.dictating = None, False
        if not quiet:
            self.say("Cancelled. The computer stays on." if active else "Okay.")

    def lock(self):
        self.sys.lock()

    # --- about Jay
    def set_mode(self, mode):
        self.cfg["mode"] = "auto" if mode.lower().startswith("auto") else mode.lower()
        self._net = (0, False)
        save_config(self.cfg)
        self.say({"auto": "I'll go online whenever there's internet.",
                  "online": "Online mode.",
                  "offline": "Offline mode. Nothing leaves this computer."}[self.cfg["mode"]])

    def tell_mode(self):
        self.say("I'm online." if self.online() else "I'm offline.")

    def pause(self):
        self.say("Microphone off. Use my tray icon to wake me.")
        self.paused = True

    def quit(self):
        self.say("Goodbye.")
        self.on_quit()

    def help(self):
        self.say("I can open and close apps and files, find files, type for you, check your "
                 "email, search the web, read pages aloud, and shut down or restart the computer.")

    def tell_time(self):
        self.say("It's " + dt.datetime.now().strftime("%I:%M %p").lstrip("0"))

    def tell_date(self):
        now = dt.datetime.now()
        self.say(f"It's {now:%A}, {now.day} {now:%B %Y}")

    # --- email
    def _mail_ready(self):
        if not self.mail.configured:
            self.say("Your email isn't connected yet. Run the email setup first.")
            return False
        return self.need_net()

    def _list_mail(self, total, label):
        if not total:
            return self.say(f"You have no {label}.")
        lines = [f"{i}, from {m['from']}: {m['subject']}." for i, m in enumerate(self.messages, 1)]
        self.say(f"You have {total} {label}. " +
                 ("Here are the newest. " if total > len(lines) else "") + " ".join(lines))

    def check_email(self):
        if self._mail_ready():
            total, self.messages = self.mail.search()
            self._list_mail(total, "unread email" + "s" * (total != 1))

    def email_from(self, sender):
        if self._mail_ready():
            total, self.messages = self.mail.search(sender)
            self._list_mail(total, f"email{'s' * (total != 1)} from {sender}")

    def read_email(self, number):
        n = to_number(number)
        if not self._mail_ready():
            return
        if not self.messages:
            self.messages = self.mail.search()[1]
        if not 1 <= n <= len(self.messages):
            return self.say(f"I don't have an email number {n}.")
        m = self.messages[n - 1]
        text = self.mail.body(m["uid"]) or "There is no readable text in it."
        self.say(f"From {m['from']}. {m['subject']}. " + text[:700] +
                 (" ... That's the first part." if len(text) > 700 else ""))

    # --- reading aloud
    TERMINALS = {"cmd", "powershell", "pwsh", "windowsterminal", "conhost", "putty"}

    def read_page(self):
        self._read_aloud(True)

    def read_selection(self):
        self._read_aloud(False)

    def _read_aloud(self, everything):
        # In a terminal, Ctrl+C can stop a running program instead of copying.
        if self.sys.foreground_process() in self.TERMINALS:
            return self.say("I can't read from a command window.")
        text = re.sub(r"(?:https?://|www\.)\S+", "", self.sys.copy_text(everything))
        lines = [" ".join(line.split()) for line in text.splitlines()]
        lines = [line for line in lines if re.search(r"\w", line)]
        if not lines:
            return self.say("I couldn't find any text to read. Click on the page, then ask again."
                            if everything else "Nothing is selected.")
        self.say("Press Escape to stop me.\n" + "\n".join(lines))

    # --- programs
    def best_app(self, spoken):
        q = normal(spoken)
        return max(((score(q, normal(n)), n) for n in self.apps), default=(0, None))

    def list_programs(self):
        names = sorted(self.sys.installed_programs() | set(self.apps), key=str.lower)
        out = DATA / "installed programs.txt"
        out.write_text("\n".join(names), "utf-8")
        self.sys.open_path(out)
        self.say(f"I found {len(names)} programs. The list is on your screen.")

    def is_installed(self, spoken):
        q = normal(spoken)
        names = self.sys.installed_programs() | set(self.apps)
        best = max(((score(q, normal(n)), n) for n in names), default=(0, None))
        self.say(f"Yes, {best[1]} is installed." if best[0] >= 80 else f"No, I can't find {spoken}.")

    # --- files
    def _folder(self, spoken):
        q = normal(spoken).removesuffix(" folder")
        for name in (q, q + "s"):
            if name in self.folders:
                return self.folders[name]

    def list_folder(self, spoken):
        folder = self._folder(spoken)
        if folder is None:
            hits = self.index.find(spoken, "folder", 1)
            if not hits:
                return self.say(f"I couldn't find a folder called {spoken}.")
            folder = hits[0]
        items = sorted((p for p in folder.iterdir() if p.name.lower() != "desktop.ini"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        if not items:
            return self.say(f"{folder.name} is empty.")
        self.results = items[:5]
        self.say(f"{folder.name} has {len(items)} items. The newest: " + self._numbered())

    def _numbered(self):
        return " ".join(f"{i}, {p.name}." for i, p in enumerate(self.results, 1))

    def _search(self, spoken, kind):
        kind = "file" if kind == "document" else kind
        self.results = self.index.find(spoken, kind)
        if not self.results:
            self.say("I'm still going through your files. Try again in a minute."
                     if not self.index.ready else f"I couldn't find {spoken}.")
        return self.results

    def find_kind(self, kind, spoken):
        if self._search(spoken, kind.lower()):
            self.say("I found: " + self._numbered() + " Say, open number one, to open it.")

    def find_any(self, spoken):
        if self._search(spoken, None):
            self.say("I found: " + self._numbered() + " Say, open number one, to open it.")

    def open_result(self, number):
        n = to_number(number)
        if not 1 <= n <= len(self.results):
            return self.say("I don't have a result with that number.")
        self._open_file(self.results[n - 1])

    def _open_file(self, path):
        if path.suffix.lower() in RUNS_CODE and path.is_file():
            return self.ask(f"{path.name} is a program or script. Should I run it?",
                            lambda: self.sys.open_path(path))
        self.sys.open_path(path)
        self.say(f"Opening {path.name}.")

    def open_kind(self, kind, spoken):
        kind = kind.lower()
        folder = self._folder(spoken) if kind == "folder" else None
        if folder:
            self._open_file(folder)
        elif self._search(spoken, kind):
            self._open_file(self.results[0])

    def open_kind_after(self, spoken, kind):
        self.open_kind(kind, spoken)

    def open_anything(self, spoken):
        """An app, a well-known folder, a website or a file, whichever fits best."""
        folder = self._folder(spoken)
        if folder:
            return self._open_file(folder)
        points, app = self.best_app(spoken)
        site = SITES.get(normal(spoken))
        if points < 95 and (site or self._as_domain(spoken)):
            return self.go_to(spoken)
        hits = self.index.find(spoken, limit=1) if points < 90 else []
        file_points = score(normal(spoken), normal(hits[0].stem)) if hits else 0
        if points >= 75 and points >= file_points:
            self.sys.launch_app(self.apps[app])
            return self.say(f"Opening {app}.")
        if hits and file_points >= 75:
            return self._open_file(hits[0])
        self.say(f"I couldn't find {spoken}.")

    # --- closing
    def close_current(self):
        self.sys.press("alt", "f4")

    def close(self, spoken):
        q = normal(spoken).split()
        windows = self.sys.list_windows()

        def matches(text):
            words = normal(text).split()
            return bool(q) and all(any(w.startswith(p) for w in words) for p in q)

        # App name: the process, or the last part of the title ("notes.txt - Notepad").
        # File Explorer shares its process with the taskbar, so match it by title only.
        apps = [w for w in windows if (w[2] != "explorer" and matches(w[2]))
                or matches(re.split(r" [-\u2013\u2014] ", w[1])[-1])]
        exact = [w for w in apps if normal(w[2]) == " ".join(q)]
        if exact or apps:
            for w in exact or apps:
                self.sys.close_window(w[0])
            return self.say(f"Closing {spoken}.")
        for hwnd, title, proc in windows:
            if matches(title):
                if proc not in self.sys.TABBED:
                    self.sys.close_window(hwnd)
                elif not self.sys.close_tab(hwnd):
                    return self.say(f"I found {spoken} but couldn't bring it to the front.")
                return self.say(f"Closing {spoken}.")
        self.say(f"{spoken} doesn't seem to be open.")

    # --- web
    @staticmethod
    def _as_domain(spoken):
        s = re.sub(r"\s*\bdot\b\s*", ".", spoken.lower())
        s = re.sub(r"^https?://", "", s).replace(" ", "")
        ok = re.fullmatch(r"([a-z0-9-]+\.)+(com|org|net|edu|gov|io|co|gh|uk|ng|ai|app|dev|tv|info|me)", s)
        return s if ok else None

    def go_to(self, spoken):
        if self.need_net():
            site, domain = SITES.get(normal(spoken)), self._as_domain(spoken)
            if site or domain:
                self.sys.open_url(site or "https://" + domain)
                self.say(f"Opening {spoken}.")
            else:
                self.web_search(spoken)

    def web_search(self, query):
        if self.need_net():
            self.sys.open_url("https://www.google.com/search?q=" + urllib.parse.quote_plus(query))
            self.say(f"Here's what I found for {query}.")

    def youtube(self, query):
        if self.need_net():
            self.sys.open_url("https://www.youtube.com/results?search_query="
                              + urllib.parse.quote_plus(query))
            self.say(f"Here's {query} on YouTube.")

    def look_up(self, topic):
        if not self.need_net():
            return
        answer = None
        try:
            answer = self._wikipedia(topic)
        except (OSError, ValueError, KeyError):
            log.exception("Wikipedia lookup failed")
        self.say("From Wikipedia: " + answer) if answer else self.web_search(topic)

    @staticmethod
    def _wikipedia(topic):
        params = urllib.parse.urlencode({
            "action": "query", "format": "json", "generator": "search",
            "gsrsearch": topic, "gsrlimit": 1, "prop": "extracts",
            "exintro": 1, "explaintext": 1, "exsentences": 2})
        request = urllib.request.Request("https://en.wikipedia.org/w/api.php?" + params,
                                         headers={"User-Agent": "JayAssistant/1.0 (personal use)"})
        with urllib.request.urlopen(request, timeout=8) as r:
            pages = json.load(r).get("query", {}).get("pages", {})
        for page in pages.values():
            title, words = normal(page["title"]), normal(topic).split()
            # A loosely related page would be a wrong answer; let Google handle those.
            if page.get("extract") and any(w in title.split() for w in words if len(w) > 3
                                           or len(words) == 1):
                return page["extract"].strip()
        return None


# ------------------------------------------------------------ speaking and listening

class Voice:
    """Speaks with the voices built into Windows, so it always works offline."""

    def __init__(self, interrupted=lambda: False):
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()        # needed once on the thread that speaks
        self.engine = win32com.client.Dispatch("SAPI.SpVoice")
        self.interrupted = interrupted

    def __call__(self, text):
        escape = ctypes.windll.user32.GetAsyncKeyState
        escape(0x1B)                        # forget any earlier press
        self.engine.Speak(text, 1 | 16)     # in the background; plain text, not markup
        while not self.engine.WaitUntilDone(100):
            if escape(0x1B) or self.interrupted():
                self.engine.Speak("", 1 | 2)    # 2 = drop everything still queued
                break


class Listener:
    """Waits for "Jay" using on-device recognition, then passes on the command.

    Only speech addressed to Jay is ever sent online, and only in online mode.
    """
    # Ways online recognition tends to spell the name once we know it was said.
    LOOSE = {"jay", "j", "jae", "jai", "jade", "jake", "jane", "dre", "day", "chay"}
    GREETING = {"hey", "hi", "hello", "ok", "okay"}

    def __init__(self, jay, recognise_online=None):
        self.jay = jay
        self.wake = {w.lower() for w in jay.cfg["wake_words"]}
        self.recognise_online = recognise_online or self._google
        self.listen_until = 0
        self.stop = threading.Event()

    def split_wake(self, text, words):
        tokens = text.split()
        for i, t in enumerate(tokens[:3]):
            if t.lower().strip(",.!?") in words:
                return True, " ".join(tokens[i + 1:])
        return False, text

    def _google(self, audio):
        import speech_recognition as sr
        r = sr.Recognizer()
        r.operation_timeout = 6
        try:
            return r.recognize_google(sr.AudioData(audio, RATE, 2),
                                      language=self.jay.cfg["speech_language"])
        except (sr.UnknownValueError, sr.RequestError, OSError) as e:
            log.info("Online recognition unavailable (%s); using offline", type(e).__name__)
            return None

    def utterance(self, text, audio, started):
        """Handle one finished phrase. `started` is when the person began speaking."""
        jay = self.jay
        woke, command = self.split_wake(text, self.wake)
        if not (woke or jay.dictating or started < self.listen_until):
            return
        self.listen_until = 0
        if (command or not woke) and jay.online():
            better = self.recognise_online(audio)
            if better:
                command = better
                if woke:
                    found, command = self.split_wake(better, self.LOOSE | self.wake)
                    if not found and command.split()[0].lower() in self.GREETING:
                        command = command.partition(" ")[2]
        if jay.dictating and not woke:
            if re.fullmatch(r"stop (dictation|typing)\W*", command, re.I):
                jay.stop_dictation()
            elif command.lower() not in ("", "the", "huh"):     # noise, not speech
                jay._run(jay.sys.type, spoken_punctuation(command) + " ")
            return
        if command:
            jay.handle(command)
        else:
            jay.say("Yes?")
            self.listen_until = time.time() + 8
        if jay.pending:
            self.listen_until = time.time() + 12

    def run(self):
        import sounddevice as sd
        import vosk
        vosk.SetLogLevel(-1)
        model = vosk.Model(model_name=MODEL_NAME)
        self.jay.say("Jay is ready.")
        while not self.stop.is_set():
            if self.jay.paused:
                time.sleep(0.3)
                continue
            try:
                self._listen(sd, vosk.KaldiRecognizer(model, RATE))
            except Exception:
                log.exception("Microphone problem; trying again in 5 seconds")
                time.sleep(5)
                sd._terminate()         # makes PortAudio notice newly plugged-in mics
                sd._initialize()

    def _listen(self, sd, recogniser):
        blocks = queue.Queue()
        with sd.RawInputStream(samplerate=RATE, blocksize=4000, dtype="int16", channels=1,
                               device=self.jay.cfg["microphone"],
                               callback=lambda data, *_: blocks.put(bytes(data))):
            audio, started = bytearray(), None
            while not self.stop.is_set() and not self.jay.paused:
                block = blocks.get(timeout=5)       # queue.Empty means the mic went away
                audio += block
                del audio[:-RATE * 2 * 25]          # keep at most the last 25 seconds
                if not recogniser.AcceptWaveform(block):
                    if started is None and json.loads(recogniser.PartialResult())["partial"]:
                        started = time.time()
                    continue
                text = json.loads(recogniser.Result())["text"]
                if text:
                    self.utterance(text, bytes(audio), started or time.time())
                    while not blocks.empty():       # drop what the mic heard while Jay talked
                        blocks.get_nowait()
                    recogniser.Reset()
                audio, started = bytearray(), None


# ------------------------------------------------------------ running

def setup_email(cfg):
    print("Jay reads your inbox over IMAP. It cannot send, change or delete mail.")
    print("Gmail and Yahoo need an 'app password', not your normal one:")
    print("  Gmail: https://myaccount.google.com/apppasswords")
    address = input("Email address: ").strip()
    host = Mail.HOSTS.get(address.rpartition("@")[2].lower())
    host = host or input("IMAP server (ask your provider): ").strip()
    password = getpass.getpass("App password (nothing shows as you type): ").replace(" ", "")
    try:
        with imaplib.IMAP4_SSL(host, timeout=20) as box:
            box.login(address, password)
    except (imaplib.IMAP4.error, OSError) as e:
        sys.exit(f"Could not sign in: {e}")
    import keyring
    keyring.set_password("JayAssistant", address, password)
    cfg.update(email_address=address, imap_host=host)
    save_config(cfg)
    print("Connected. The password is in Windows Credential Manager, not in a file.")


def tray(jay, listener):
    import pystray
    from PIL import Image, ImageDraw

    def picture(colour):
        img = Image.new("RGBA", (64, 64))
        d = ImageDraw.Draw(img)
        d.ellipse((2, 2, 62, 62), fill=colour)
        d.line((38, 16, 38, 40), fill="white", width=7)
        d.arc((20, 28, 41, 50), 0, 180, fill="white", width=7)
        return img

    on, off = picture("#1f7a5c"), picture("#8a8a8a")

    def toggle(icon, _):
        jay.paused = not jay.paused

    def mode(name):
        def choose(icon, _):
            jay.cfg["mode"], jay._net = name, (0, False)
            save_config(jay.cfg)
        return pystray.MenuItem(name.capitalize(), choose, radio=True,
                                checked=lambda _: jay.cfg["mode"] == name)

    def close(icon=None, _=None):
        listener.stop.set()
        tray_icon.stop()

    tray_icon = pystray.Icon("Jay", on, "Jay is listening", pystray.Menu(
        pystray.MenuItem("Microphone on", toggle, checked=lambda _: not jay.paused, default=True),
        pystray.MenuItem("Mode", pystray.Menu(mode("auto"), mode("online"), mode("offline"))),
        pystray.MenuItem("Open settings file", lambda *_: jay.sys.open_path(CONFIG_FILE)),
        pystray.MenuItem("Open log", lambda *_: jay.sys.open_path(LOG_FILE)),
        pystray.MenuItem("Quit", close)))
    jay.on_quit = close

    def refresh(icon):
        icon.visible = True
        shown = None
        while not listener.stop.is_set():
            if shown != jay.paused:
                shown = jay.paused
                icon.icon = off if shown else on
                icon.title = "Jay: microphone off" if shown else "Jay is listening"
                icon.update_menu()
            time.sleep(0.3)
    tray_icon.run(setup=refresh)


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.handlers.RotatingFileHandler(
                            LOG_FILE, maxBytes=500_000, backupCount=1, encoding="utf-8")])
    cfg = load_config()
    if arg in ("-h", "--help"):
        return print(__doc__)
    if arg == "--setup-email":
        return setup_email(cfg)
    if arg == "--forget-email":
        import keyring
        import keyring.errors
        if cfg["email_address"]:
            try:
                keyring.delete_password("JayAssistant", cfg["email_address"])
            except keyring.errors.PasswordDeleteError:
                pass                    # already gone
            cfg.update(email_address="", imap_host="")
            save_config(cfg)
        return print("No email password is saved.")
    if arg == "--download-model":
        import vosk
        vosk.Model(model_name=MODEL_NAME)
        return print("Offline speech model is ready.")
    if arg == "--list-mics":
        import sounddevice as sd
        return print(sd.query_devices())
    if sys.platform != "win32":
        sys.exit("Jay controls Windows, so it only runs there.")
    system = Windows()
    if arg in ("--install-startup", "--remove-startup"):
        system.set_startup(arg == "--install-startup")
        return print("Done.")
    if arg not in ("", "--text"):
        sys.exit(__doc__)

    if arg == "--text":
        jay = Jay(cfg, system, lambda t: print("Jay:", t))
        threading.Thread(target=jay.load, daemon=True).start()
        jay.on_quit = lambda: os._exit(0)
        print("Type commands without 'Jay'. Say quit to leave.")
        while True:
            jay.handle(input("You: "))

    # Only one Jay at a time.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    mutex = kernel32.CreateMutexW(None, False, "JayAssistantRunning")  # noqa: F841 (kept alive)
    if ctypes.get_last_error() == 183:
        sys.exit("Jay is already running. Look for its icon near the clock.")

    jay = Jay(cfg, system, lambda t: None)
    listener = Listener(jay)

    def worker():
        try:
            jay.say = Voice(lambda: jay.paused)
            listener.run()
        except Exception:
            log.exception("Jay had to stop")
            ctypes.windll.user32.MessageBoxW(
                None, f"Jay had to stop. Details are in:\n{LOG_FILE}", "Jay", 0x10)
            jay.on_quit()

    threading.Thread(target=jay.load, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()
    tray(jay, listener)


if __name__ == "__main__":
    main()
