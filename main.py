import speech_recognition as sr
import pyttsx3
import subprocess
import webbrowser
import urllib.parse
import datetime
import os
import psutil
import time
import ctypes
import winreg
import sys
import argparse
import json
import queue
import threading
import re
import unicodedata
from pathlib import Path

from openai import OpenAI
from pycaw.pycaw import AudioUtilities

# 画面を見る機能（別ファイルのアドオン）
from jarvis_vision import handle_vision_command
import jarvis_bargein
import jarvis_tools
import jarvis_dryrun
import jarvis_stt


# =========================================================
# JARVIS 設定
# =========================================================

WM_CLOSE = 0x0010

# 何秒間話しかけなかったら再び待機状態にするか
LISTEN_TIMEOUT = 8

# 1回の発話を最大何秒聞くか
PHRASE_TIME_LIMIT = 10

# 起動後はウェイクワード不要。待機中だけ次の呼びかけを待つ。
WAKE_WORDS = ("ジャービス", "jarvis", "じゃーびす")
SLEEP_WORDS = ("おやすみ", "待機して", "待機モード", "会話終了")
MAX_HISTORY_MESSAGES = 30

DATA_DIR = Path(os.getenv("APPDATA", str(Path.home()))) / "JARVIS"
HISTORY_FILE = DATA_DIR / "conversation.json"
MEMORY_FILE = DATA_DIR / "memory.json"
OPERATIONS_FILE = DATA_DIR / "operations.json"
DEBUG_LOG_FILE = DATA_DIR / "debug.log"
JSON_WRITE_LOCK = threading.RLock()
OPERATIONS_LOCK = threading.RLock()

keyboard_queue = queue.Queue()
TIMER_NOTIFICATION = object()
active_timer = None
active_timer_generation = 0
timer_lock = threading.Lock()
conversation_history = []
long_term_memories = []
operation_history = []
active_target = None
tracked_targets = []
pending_action = None
shutdown_confirmation_pending = False


# =========================================================
# OpenAI
# =========================================================

try:
    client = OpenAI()
except Exception as e:
    client = None
    print("OpenAI初期化エラー:", e)


def load_json(path, default):

    try:
        with open(path, "r", encoding="utf-8") as file:
            value = json.load(file)
        return value if isinstance(value, type(default)) else default
    except (OSError, json.JSONDecodeError):
        return default


conversation_history = load_json(HISTORY_FILE, [])
long_term_memories = load_json(MEMORY_FILE, [])
operation_history = load_json(OPERATIONS_FILE, [])


def save_json(path, value):

    with JSON_WRITE_LOCK:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            with open(temp_path, "w", encoding="utf-8") as file:
                json.dump(value, file, ensure_ascii=False, indent=2)

            for attempt in range(5):
                try:
                    os.replace(temp_path, path)
                    break
                except OSError as e:
                    if getattr(e, "winerror", None) != 32 or attempt == 4:
                        raise
                    debug_log(
                        f"[JSON] replace temporarily locked; retry={attempt + 1}, "
                        f"path={str(path)!r}"
                    )
                    time.sleep(0.05 * (attempt + 1))
        finally:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                debug_log(f"[JSON] temporary file cleanup failed: {str(temp_path)!r}, error={e!r}")


def debug_log(message):

    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.datetime.now().isoformat(timespec="seconds")
        with open(DEBUG_LOG_FILE, "a", encoding="utf-8") as file:
            file.write(f"[{timestamp}] {message}\n")
    except Exception as e:
        print("デバッグログ保存エラー:", e)


def record_operation(action, target_type=None, target=None, details=None):

    event = {
        "action": action,
        "target_type": target_type,
        "target": target,
        "details": details,
        "recorded_at": datetime.datetime.now().isoformat(timespec="seconds")
    }
    with OPERATIONS_LOCK:
        operation_history.append(event)
        operation_history[:] = operation_history[-100:]

        try:
            save_json(OPERATIONS_FILE, list(operation_history))
        except Exception as e:
            print("操作履歴の保存エラー:", e)
            debug_log(f"[OPERATIONS] save failed: {e!r}")


# =========================================================
# 音声エンジン
# =========================================================

TTS_RATE = 175
TTS_VOLUME = 1.0
TTS_LOCK = threading.RLock()


# =========================================================
# 音声認識
# =========================================================

recognizer = sr.Recognizer()

recognizer.energy_threshold = 300
recognizer.dynamic_energy_threshold = True
recognizer.pause_threshold = 0.8


# =========================================================
# 最後に開いたもの
# =========================================================

last_opened_type = None
last_opened_target = None
last_opened_hwnd = None
last_closed_target = None


def remember_opened(
    item_type,
    target=None,
    hwnd=None
):

    global last_opened_type
    global last_opened_target
    global last_opened_hwnd
    global active_target
    global last_closed_target

    last_closed_target = None
    last_opened_type = item_type
    last_opened_target = target
    last_opened_hwnd = hwnd

    active_target = {
        "type": item_type,
        "target": target,
        "hwnd": hwnd
    }
    tracked_targets.append(active_target)
    tracked_targets[:] = tracked_targets[-30:]
    record_operation("opened", item_type, target)
    debug_log(
        "remember_opened called: "
        f"type={last_opened_type!r}, target={last_opened_target!r}, "
        f"hwnd={last_opened_hwnd!r}, active_target={active_target!r}, "
        f"tracked_targets={tracked_targets!r}, last_closed_target={last_closed_target!r}"
    )


def clear_opened():

    global last_opened_type
    global last_opened_target
    global last_opened_hwnd
    global active_target
    global last_closed_target

    previous = active_target
    last_closed_target = dict(previous) if previous else None

    last_opened_type = None
    last_opened_target = None
    last_opened_hwnd = None

    if previous:
        try:
            tracked_targets.remove(previous)
        except ValueError:
            pass
        record_operation("closed", previous.get("type"), previous.get("target"))

    # If another JARVIS-opened target is still active, make it the new referent.
    active_target = tracked_targets[-1] if tracked_targets else None
    if active_target:
        last_opened_type = active_target.get("type")
        last_opened_target = active_target.get("target")
        last_opened_hwnd = active_target.get("hwnd")
    debug_log(
        "clear_opened後: "
        f"last_closed_target={last_closed_target!r}, "
        f"active_target={active_target!r}, "
        f"last_opened_type={last_opened_type!r}, "
        f"last_opened_target={last_opened_target!r}, "
        f"last_opened_hwnd={last_opened_hwnd!r}, "
        f"tracked_targets={tracked_targets!r}"
    )


# =========================================================
# 音声出力
# =========================================================

def make_speech_text(text):

    speech_text = str(text)
    speech_text = re.sub(
        r"\[[^\]]+\]\(\s*https?://[^)]*\)",
        "",
        speech_text,
        flags=re.IGNORECASE
    )

    def remove_url(match):
        url = match.group(0)
        trailing_punctuation = re.search(r"[、。，．！？!?.,;；:：]+$", url)
        return trailing_punctuation.group(0) if trailing_punctuation else ""

    speech_text = re.sub(
        r"(?:https?://|www\.)[^\s<>()\]]+",
        remove_url,
        speech_text,
        flags=re.IGNORECASE
    )
    speech_text = re.sub(r"【\s*\d+\s*】", "", speech_text)
    speech_text = re.sub(r"[ \t]*\r?\n[ \t]*", "\n", speech_text)
    speech_text = re.sub(r"[ \t]{2,}", " ", speech_text)
    speech_text = re.sub(r"\n{2,}", "\n", speech_text)
    return speech_text.strip()


def speak(text, source="command"):

    print("JARVIS：" + text)
    speech_text = make_speech_text(text)
    thread_name = threading.current_thread().name
    debug_log(
        f"[TTS] start: source={source!r}, chars={len(speech_text)}, "
        f"thread={thread_name!r}"
    )

    if not speech_text:
        debug_log(f"[TTS] skipped empty speech text: source={source!r}")
        return

    with TTS_LOCK:
        try:
            debug_log(f"[TTS] speak start: source={source!r}")
            jarvis_bargein.speak(
                speech_text,
                rate=TTS_RATE,
                volume=TTS_VOLUME
            )
            debug_log(f"[TTS] speak complete: source={source!r}")
        except Exception as e:
            debug_log(f"[TTS] exception: source={source!r}, error={e!r}")
            print("音声出力エラー:", e)


# =========================================================
# 時刻
# =========================================================

def get_time():

    now = datetime.datetime.now()

    return (
        f"現在の時刻は"
        f"{now.hour}時"
        f"{now.minute}分です。"
    )


# =========================================================
# 日付
# =========================================================

def get_date():

    now = datetime.datetime.now()

    weekdays = [
        "月曜日",
        "火曜日",
        "水曜日",
        "木曜日",
        "金曜日",
        "土曜日",
        "日曜日"
    ]

    return (
        f"今日は"
        f"{now.year}年"
        f"{now.month}月"
        f"{now.day}日、"
        f"{weekdays[now.weekday()]}です。"
    )


# =========================================================
# PC情報
# =========================================================

def get_pc_status():

    cpu = psutil.cpu_percent(
        interval=1
    )

    memory = psutil.virtual_memory()

    battery = psutil.sensors_battery()

    text = (
        f"CPU使用率は"
        f"{cpu}パーセント、"
        f"メモリ使用率は"
        f"{memory.percent}パーセントです。"
    )

    if battery:

        text += (
            f" バッテリー残量は"
            f"{battery.percent}パーセントです。"
        )

    return text


# =========================================================
# 音量
# =========================================================

def get_volume_interface():

    devices = AudioUtilities.GetSpeakers()

    return devices.EndpointVolume


def volume_up():

    try:

        volume = get_volume_interface()

        current = (
            volume.GetMasterVolumeLevelScalar()
        )

        new_volume = min(
            current + 0.1,
            1.0
        )

        volume.SetMasterVolumeLevelScalar(
            new_volume,
            None
        )

        speak(
            "音量を上げました。"
        )

    except Exception as e:

        print(
            "音量エラー:",
            e
        )

        speak(
            "音量を変更できませんでした。"
        )


def volume_down():

    try:

        volume = get_volume_interface()

        current = (
            volume.GetMasterVolumeLevelScalar()
        )

        new_volume = max(
            current - 0.1,
            0.0
        )

        volume.SetMasterVolumeLevelScalar(
            new_volume,
            None
        )

        speak(
            "音量を下げました。"
        )

    except Exception as e:

        print(
            "音量エラー:",
            e
        )

        speak(
            "音量を変更できませんでした。"
        )


def set_volume(percent):

    if not 0 <= percent <= 100:
        speak("音量は0から100の範囲で指定してください。")
        return False

    try:
        volume = get_volume_interface()
        volume.SetMasterVolumeLevelScalar(percent / 100, None)
        speak(f"音量を{percent}パーセントに設定しました。")
        return True
    except Exception as e:
        print("音量設定エラー:", e)
        speak("音量を変更できませんでした。")
        return False


def mute_volume():

    try:

        volume = get_volume_interface()

        volume.SetMute(
            1,
            None
        )
        print("ミュート後の状態:", volume.GetMute())

        speak(
            "ミュートしました。"
        )

    except Exception as e:

        print(
            "ミュートエラー:",
            e
        )

        speak(
            "ミュートできませんでした。"
        )


def unmute_volume():

    try:

        volume = get_volume_interface()
        volume.SetMute(0, None)
        muted = volume.GetMute()
        print("ミュート解除後の状態:", muted)
        speak("ミュートを解除しました。")

    except Exception as e:

        print("ミュート解除エラー:", e)
        speak("ミュートを解除できませんでした。")


# =========================================================
# Windows特殊フォルダ
# =========================================================

def get_user_shell_folder(
    folder_name
):

    try:

        key_path = (
            r"Software\Microsoft\Windows"
            r"\CurrentVersion"
            r"\Explorer\User Shell Folders"
        )

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            key_path
        ) as key:

            value, _ = (
                winreg.QueryValueEx(
                    key,
                    folder_name
                )
            )

        value = os.path.expandvars(value)
        value = os.path.expanduser(value)
        value = os.path.normpath(value)

        if os.path.isdir(value):

            return value

    except Exception as e:

        print(
            "特殊フォルダ取得エラー:",
            e
        )

    return None


def get_desktop_path():

    path = get_user_shell_folder(
        "Desktop"
    )

    if path:

        return path

    candidates = [
        os.path.expanduser(
            "~/Desktop"
        ),
        os.path.expanduser(
            "~/OneDrive/Desktop"
        ),
        os.path.expanduser(
            "~/OneDrive/デスクトップ"
        )
    ]

    for path in candidates:

        if os.path.isdir(path):

            return path

    return None


def get_downloads_path():

    path = get_user_shell_folder(
        "Downloads"
    )

    if path:

        return path

    candidates = [
        os.path.expanduser(
            "~/Downloads"
        ),
        os.path.expanduser(
            "~/OneDrive/Downloads"
        ),
        os.path.expanduser(
            "~/OneDrive/ダウンロード"
        )
    ]

    for path in candidates:

        if os.path.isdir(path):

            return path

    return None


def get_documents_path():

    path = get_user_shell_folder(
        "Personal"
    )

    if path:

        return path

    candidates = [
        os.path.expanduser(
            "~/Documents"
        ),
        os.path.expanduser(
            "~/OneDrive/Documents"
        ),
        os.path.expanduser(
            "~/OneDrive/ドキュメント"
        )
    ]

    for path in candidates:

        if os.path.isdir(path):

            return path

    return None


# =========================================================
# Explorerウィンドウ検索
# =========================================================

def get_explorer_hwnd(
    folder_path
):

    if not folder_path:

        return None

    env = os.environ.copy()

    env["JARVIS_FOLDER"] = folder_path

    powershell_script = r'''
$shell = New-Object -ComObject Shell.Application

$target = [System.IO.Path]::GetFullPath($env:JARVIS_FOLDER)

foreach ($window in @($shell.Windows())) {

    try {

        $path = $window.Document.Folder.Self.Path

        if ($path) {

            $current =
                [System.IO.Path]::GetFullPath($path)

            if (
                $current.TrimEnd('\') -ieq
                $target.TrimEnd('\')
            ) {

                Write-Output $window.HWND

                exit 0
            }
        }

    } catch {}
}

exit 1
'''

    for _ in range(10):

        try:

            result = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    powershell_script
                ],
                capture_output=True,
                text=True,
                env=env,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW
                )
            )

            output = result.stdout.strip()

            if output:

                try:

                    hwnd = int(output)

                    if hwnd != 0:

                        return hwnd

                except ValueError:

                    pass

        except Exception as e:

            print(
                "Explorer検索エラー:",
                e
            )

        time.sleep(0.5)

    return None


# =========================================================
# フォルダを開く
# =========================================================

def open_folder(
    folder_path,
    name
):

    if not folder_path:

        speak(
            f"{name}の場所が"
            f"見つかりませんでした。"
        )

        return

    try:

        subprocess.Popen(
            [
                "explorer.exe",
                folder_path
            ],
            creationflags=(
                subprocess.CREATE_NO_WINDOW
            )
        )

        time.sleep(1.2)

        hwnd = get_explorer_hwnd(
            folder_path
        )

        remember_opened(
            "folder",
            folder_path,
            hwnd
        )

        speak(
            f"{name}を開きました。"
        )

        print(
            "Explorer HWND:",
            hwnd
        )

    except Exception as e:

        print(
            "フォルダ起動エラー:",
            e
        )

        speak(
            f"{name}を"
            f"開けませんでした。"
        )


# =========================================================
# HWNDでウィンドウを閉じる
# =========================================================

def close_window_by_hwnd(
    hwnd,
    context=None,
    wait=True
):

    if not hwnd:

        return False

    try:

        user32 = ctypes.windll.user32
        is_window = bool(user32.IsWindow(hwnd))
        if context:
            debug_log(
                f"{context}: window_details={get_window_details(hwnd)!r}, "
                f"IsWindow={is_window}"
            )

        if not is_window:

            if context:
                debug_log(f"{context}: WM_CLOSE未送信、ウィンドウ残存=False")

            return False

        result = user32.PostMessageW(
            hwnd,
            WM_CLOSE,
            0,
            0
        )
        if context:
            debug_log(f"{context}: PostMessageW(WM_CLOSE) result={result}")

        if not result:

            if context:
                debug_log(
                    f"{context}: WM_CLOSE失敗時のウィンドウ残存="
                    f"{bool(user32.IsWindow(hwnd))}"
                )

            return False

        # Bulk close queues WM_CLOSE for all windows first. Preserve the
        # existing wait-and-verify behavior for every other caller.
        if not wait:
            return True

        time.sleep(0.8)

        remaining = bool(user32.IsWindow(hwnd))
        if context:
            debug_log(f"{context}: ウィンドウ残存={remaining}")
        if not remaining:

            return True

        time.sleep(0.7)

        remaining = bool(user32.IsWindow(hwnd))
        if context:
            debug_log(f"{context}: 再確認後ウィンドウ残存={remaining}")
        return not remaining

    except Exception as e:

        if context:
            debug_log(f"{context}: close_window_by_hwnd例外={e!r}")

        print(
            "ウィンドウ終了エラー:",
            e
        )

        return False


# =========================================================
# 開いている通常アプリをまとめて閉じる
# =========================================================

CLOSE_ALL_PROTECTED_PROCESSES = {
    "explorer.exe", "system", "system idle process", "registry",
    "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
    "services.exe", "lsass.exe", "svchost.exe", "dwm.exe",
    "fontdrvhost.exe", "sihost.exe", "shellexperiencehost.exe",
    "startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe",
    "runtimebroker.exe", "taskhostw.exe", "ctfmon.exe",
    "windowsterminal.exe", "openconsole.exe", "conhost.exe"
}
CLOSE_ALL_PROTECTED_CLASSES = {
    "progman", "workerw", "shell_traywnd", "shell_secondarytraywnd",
    "notifyiconoverflowwindow"
}


def get_closeable_app_windows(include_explorer=False, only_hwnd=None):

    """Return visible, titled top-level windows belonging to ordinary apps."""
    try:
        import win32gui
        import win32process
    except Exception as e:
        debug_log(f"[CLOSE_ALL] win32gui初期化失敗: {e!r}")
        return None

    candidates = []
    own_pid = os.getpid()
    protected_pids = {own_pid, 0, 4}
    try:
        protected_pids.update(
            process.pid for process in psutil.Process(own_pid).parents()
            if process.name().casefold() != "explorer.exe"
        )
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    console_hwnd = None
    try:
        ctypes.windll.kernel32.GetConsoleWindow.restype = ctypes.c_void_p
        console_hwnd = ctypes.windll.kernel32.GetConsoleWindow()
    except Exception:
        pass

    def collect(hwnd, _):
        try:
            if hwnd == console_hwnd or (only_hwnd is not None and hwnd != only_hwnd):
                return True
            if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
                return True

            title = win32gui.GetWindowText(hwnd).strip()
            class_name = win32gui.GetClassName(hwnd).strip()
            if not title or class_name.casefold() in CLOSE_ALL_PROTECTED_CLASSES:
                return True

            _thread_id, pid = win32process.GetWindowThreadProcessId(hwnd)
            if not pid or pid in protected_pids:
                return True

            try:
                process = psutil.Process(pid)
                process_name = process.name().casefold()
                explorer_folder = (
                    include_explorer and process_name == "explorer.exe"
                    and class_name.casefold() in ("cabinetwclass", "explorewclass")
                )
                if process_name in CLOSE_ALL_PROTECTED_PROCESSES and not explorer_folder:
                    return True
                if process_name in ("python.exe", "pythonw.exe") and any(
                    os.path.normcase(os.path.abspath(arg)) == os.path.normcase(os.path.abspath(__file__))
                    for arg in process.cmdline()[1:]
                ):
                    return True

                # Do not send close messages to service/system sessions.
                username = process.username().casefold()
                if any(account in username for account in (
                    "\\system", "\\local service", "\\network service"
                )):
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                # If ownership cannot be established, skip the window safely.
                return True

            candidates.append({
                "hwnd": hwnd,
                "pid": pid,
                "process_name": process_name,
                "title": title,
                "class": class_name
            })
        except Exception as e:
            debug_log(f"[CLOSE_ALL] window skipped hwnd={hwnd!r}, error={e!r}")
        return True

    try:
        win32gui.EnumWindows(collect, None)
    except Exception as e:
        debug_log(f"[CLOSE_ALL] EnumWindows失敗: {e!r}")
        return None

    if only_hwnd is None:
        debug_log(f"[WINDOWS] visible application windows={len(candidates)}")
    return candidates


def close_all_user_apps(exclude_types=None):

    windows = get_closeable_app_windows()
    if windows is not None and exclude_types:
        windows = [window for window in windows if not any(
            window_matches_app(window, target_type, preserve_browser=True)
            for target_type in exclude_types
        )]
    if windows is None:
        record_operation(
            "closed_all", "applications", None,
            details={"status": "enumeration_failed", "candidate_windows": 0}
        )
        speak("開いているアプリを確認できませんでした。")
        return True

    if not windows:
        record_operation(
            "closed_all", "applications", None,
            details={"status": "no_targets", "candidate_windows": 0}
        )
        speak("閉じるアプリはありません。")
        return True

    sent_hwnds = set()
    for window in windows:
        hwnd = window["hwnd"]
        current = get_window_details(hwnd)
        if not current.get("is_window") or current.get("pid") != window["pid"]:
            continue
        if close_window_by_hwnd(hwnd, context="close_all", wait=False):
            sent_hwnds.add(hwnd)

    # WM_CLOSE is asynchronous. Give normal application message loops a brief
    # chance to handle it, then verify the original HWND/PID pair.
    deadline = time.monotonic() + 1.0
    remaining = list(windows)
    while remaining and time.monotonic() < deadline:
        still_open = []
        for window in remaining:
            if window["hwnd"] not in sent_hwnds:
                still_open.append(window)
                continue
            current = get_window_details(window["hwnd"])
            if current.get("is_window") and current.get("pid") == window["pid"]:
                still_open.append(window)
        remaining = still_open
        if remaining:
            time.sleep(0.1)

    remaining_hwnds = {window["hwnd"] for window in remaining}
    closed_hwnds = {window["hwnd"] for window in windows} - remaining_hwnds

    # Keep JARVIS's referent list consistent with windows that actually closed.
    for entry in list(tracked_targets):
        if entry.get("hwnd") in closed_hwnds and entry is not active_target:
            try:
                tracked_targets.remove(entry)
            except ValueError:
                pass
    if active_target and active_target.get("hwnd") in closed_hwnds:
        clear_opened()

    details = {
        "status": "completed" if not remaining else "partial",
        "candidate_windows": len(windows),
        "wm_close_sent": len(sent_hwnds),
        "closed_windows": len(closed_hwnds),
        "remaining_windows": len(remaining_hwnds),
        "remaining": [
            {"hwnd": item["hwnd"], "pid": item["pid"], "title": item["title"]}
            for item in remaining
        ]
    }
    record_operation("closed_all", "applications", None, details=details)
    debug_log(f"[CLOSE_ALL] result={details!r}")

    if closed_hwnds and not remaining:
        speak("開いていたアプリを閉じました。")
    elif closed_hwnds:
        speak("閉じられるアプリを閉じました。一部のアプリは終了しませんでした。")
    else:
        speak("アプリを閉じられませんでした。")
    return True


# =========================================================
# Windows設定
# =========================================================

# Windows state stays in RAM. Window titles and screenshots are not AI input.
WINDOW_STATE_LOCK = threading.Lock()
WINDOW_STATE_STOP = threading.Event()
foreground_window_ref = None
previous_window_ref = None
pending_window_launch = None
WINDOW_APP_ALIASES = {
    "chrome": ("chrome", "クローム"),
    "notepad": ("メモ帳", "notepad"),
    "calculator": ("電卓", "calculator"),
    "settings": ("設定", "セッティング"),
    "youtube": ("youtube", "ユーチューブ", "ゆーちゅーぶ"),
    "google": ("google", "グーグル", "ぐーぐる"),
    "chatgpt": ("chatgpt", "チャットgpt", "チャットジーピーティー"),
    "explorer": ("エクスプローラー", "explorer")
}
WINDOW_APP_NAMES = {
    "chrome.exe": "Chrome", "msedge.exe": "Microsoft Edge",
    "firefox.exe": "Firefox", "notepad.exe": "メモ帳",
    "calculatorapp.exe": "電卓", "calculator.exe": "電卓",
    "systemsettings.exe": "Windows設定", "explorer.exe": "エクスプローラー"
}


def window_app_name(window):
    process_name = window["process_name"].casefold()
    if process_name == "applicationframehost.exe":
        if any(name in window["title"].casefold() for name in ("電卓", "calculator")):
            return "電卓"
        return window["title"]
    return WINDOW_APP_NAMES.get(process_name, os.path.splitext(process_name)[0])


def window_matches_app(window, target_type, preserve_browser=False):
    process_name = window["process_name"].casefold()
    browser = process_name in ("chrome.exe", "msedge.exe", "firefox.exe")
    if target_type in ("youtube", "google", "chatgpt"):
        if preserve_browser and browser:
            return True  # A background tab cannot be identified by the window title.
        title = normalized(window["title"])
        if browser and any(alias in title for alias in WINDOW_APP_ALIASES[target_type]):
            return True
        return browser and any(
            item.get("type") == target_type and item.get("hwnd") == window["hwnd"]
            for item in tracked_targets
        )
    process_map = {
        "chrome": ("chrome.exe",), "notepad": ("notepad.exe",),
        "calculator": ("calculatorapp.exe", "calculator.exe"),
        "settings": ("systemsettings.exe",), "explorer": ("explorer.exe",)
    }
    if process_name in process_map.get(target_type, ()):
        return True
    return target_type == "calculator" and process_name == "applicationframehost.exe" and window_app_name(window) == "電卓"


def get_foreground_app_window():
    import win32gui
    hwnd = win32gui.GetForegroundWindow()
    windows = get_closeable_app_windows(include_explorer=True, only_hwnd=hwnd)
    return next(iter(windows), None) if windows is not None else None


def observe_foreground_windows():
    global foreground_window_ref, previous_window_ref
    while not WINDOW_STATE_STOP.is_set():
        try:
            window = get_foreground_app_window()
            if window:
                reference = (window["hwnd"], window["pid"])
                with WINDOW_STATE_LOCK:
                    if reference != foreground_window_ref:
                        previous_window_ref = foreground_window_ref
                        foreground_window_ref = reference
        except Exception as e:
            debug_log(f"[WINDOWS] foreground tracking unavailable: {type(e).__name__}")
            return
        WINDOW_STATE_STOP.wait(0.5)


def activate_existing_window(window):
    import win32gui
    current = get_window_details(window["hwnd"])
    if not current.get("is_window") or current.get("pid") != window["pid"]:
        return False
    if win32gui.IsIconic(window["hwnd"]):
        win32gui.ShowWindow(window["hwnd"], 9)  # SW_RESTORE
    try:
        win32gui.SetForegroundWindow(window["hwnd"])
        return win32gui.GetForegroundWindow() == window["hwnd"]
    except Exception:
        return False


def speak_basic_pc_metric(metric):
    try:
        gib = 1024 ** 3
        if metric == "disk":
            system_drive = os.path.splitdrive(os.environ.get("SystemRoot", r"C:\Windows"))[0] + "\\"
            usage = psutil.disk_usage(system_drive)
            answer = f"Windowsのドライブの空き容量は約{usage.free / gib:.1f}GB、総容量は約{usage.total / gib:.1f}GBです。"
        elif metric == "memory":
            usage = psutil.virtual_memory()
            answer = f"メモリ使用量は約{usage.used / gib:.1f}GB、総容量は約{usage.total / gib:.1f}GB、使用率は{usage.percent}パーセントです。"
        elif metric == "cpu":
            answer = f"CPU使用率はおよそ{psutil.cpu_percent(interval=0.2)}パーセントです。"
        else:
            battery = psutil.sensors_battery()
            answer = f"バッテリー残量は{battery.percent}パーセントです。" if battery else "このPCではバッテリー情報を取得できません。"
        speak(answer)
        record_operation("pc_state", "system", metric)
    except Exception:
        speak("PCの状態を取得できませんでした。")


def save_requested_screenshot():
    try:
        import base64
        pictures = Path.home() / "Pictures"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                pictures = Path(os.path.expandvars(winreg.QueryValueEx(key, "My Pictures")[0]))
        except OSError:
            pass
        directory = pictures / "JARVIS Screenshots"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ("JARVIS_" + datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S_%f") + ".png")
        escaped_path = str(path).replace("'", "''")
        script = (
            "$ErrorActionPreference='Stop'; Add-Type -AssemblyName System.Windows.Forms; "
            "Add-Type -AssemblyName System.Drawing; "
            "Add-Type -TypeDefinition 'using System.Runtime.InteropServices; public static class JarvisScreenDpi { [DllImport(\"user32.dll\")] public static extern bool SetProcessDPIAware(); }'; "
            "[JarvisScreenDpi]::SetProcessDPIAware() | Out-Null; "
            "$bounds=[System.Windows.Forms.SystemInformation]::VirtualScreen; "
            "$bitmap=[System.Drawing.Bitmap]::new($bounds.Width,$bounds.Height); "
            "$graphics=[System.Drawing.Graphics]::FromImage($bitmap); try { "
            "$graphics.CopyFromScreen($bounds.Left,$bounds.Top,0,0,$bounds.Size); "
            f"$bitmap.Save('{escaped_path}',[System.Drawing.Imaging.ImageFormat]::Png) "
            "} finally { $graphics.Dispose(); $bitmap.Dispose() }"
        )
        powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", base64.b64encode(script.encode("utf-16-le")).decode("ascii")],
            check=True, timeout=20, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        with path.open("rb") as image:
            if image.read(8) != b"\x89PNG\r\n\x1a\n":
                raise RuntimeError("invalid screenshot file")
        print("スクリーンショット保存先：" + str(path))
        record_operation("screenshot", "file", str(path))
        speak("スクリーンショットを保存しました。")
    except Exception as e:
        debug_log(f"[SCREENSHOT] failed: {type(e).__name__}")
        speak("スクリーンショットを保存できませんでした。")


def handle_windows_state_command(text):
    global pending_window_launch
    command = normalized(text)
    if pending_window_launch:
        target = pending_window_launch
        pending_window_launch = None
        if command in ("はい", "起動して", "お願いします", "はいお願いします"):
            run_pending_action("open", target)
            return True
        if command in ("いいえ", "キャンセル", "やめて", "中止"):
            speak("起動をキャンセルしました。")
            return True

    conditional = ("以外" in command and ("閉じ" in command or "終了" in command)) or "だけ残して" in command or ("残して" in command and ("他" in command or "ほか" in command) and ("閉じ" in command or "終了" in command))
    switch = any(word in command for word in ("に戻って", "に切り替えて", "に切替えて", "さっき使ってたアプリに戻", "さっき使っていたアプリに戻"))
    screenshot = any(word in command for word in ("スクショ", "スクリーンショット")) and any(word in command for word in ("撮って", "とって", "保存して"))
    foreground = any(phrase in command for phrase in ("今使ってる", "今使っている", "今開いてる画面", "今開いている画面")) and any(word in command for word in ("何", "なに", "教えて"))
    listing = any(phrase in command for phrase in ("今何開いてる", "今なに開いてる", "何が起動してる", "何が起動している", "今開いてるアプリ", "今開いているアプリ"))
    if is_close_request(text) or re.search(r"(?:開いて|開けて|開く|起動して)(?:ください)?$", command):
        listing = False
    metric = None
    if "空き容量" in command or (any(word in command for word in ("pc", "パソコン")) and "容量" in command):
        metric = "disk"
    elif "メモリ" in command and any(word in command for word in ("使って", "使用", "どれくらい")):
        metric = "memory"
    elif "cpu" in command and any(word in command for word in ("使って", "使用", "どれくらい")):
        metric = "cpu"
    elif "バッテリー" in command and any(word in command for word in ("何", "％", "%", "残量", "あと")):
        metric = "battery"
    if any(word in command for word in ("とは", "意味", "仕組み", "について調べ", "比較して")):
        metric = None
    if not any((conditional, switch, screenshot, foreground, listing, metric)):
        return False
    if process_compound_command(text):
        return True
    try:
        if screenshot:
            save_requested_screenshot()
        elif metric:
            speak_basic_pc_metric(metric)
        elif conditional:
            prefix = re.split(r"以外|だけ残して|残して", command, maxsplit=1)[0]
            targets = []
            remainder = prefix
            for target, aliases in WINDOW_APP_ALIASES.items():
                for alias in aliases:
                    if alias in remainder:
                        targets.append(target)
                        remainder = remainder.replace(alias, "")
            if not targets or remainder.strip("をはとだけ、"):
                speak("残すアプリを特定できませんでした。Chrome以外閉じて、のように指定してください。")
                return True
            if any(target in ("youtube", "google", "chatgpt") for target in targets):
                speak("ブラウザーの別のタブも保護するため、ブラウザー全体を残します。")
            close_all_user_apps(exclude_types=set(targets))
        elif foreground:
            window = get_foreground_app_window()
            speak(f"現在のアプリは{window_app_name(window)}です。画面のタイトルは{window['title']}です。" if window else "現在の通常アプリを確認できませんでした。")
        else:
            windows = get_closeable_app_windows(include_explorer=True)
            if windows is None:
                speak("開いているアプリを確認できませんでした。")
            elif listing:
                names = list(dict.fromkeys(window_app_name(window) for window in windows))
                speak("現在、" + "、".join(names) + "が開いています。" if names else "開いている通常アプリはありません。")
            else:
                if "さっき使って" in command:
                    current_window = get_foreground_app_window()
                    with WINDOW_STATE_LOCK:
                        if current_window is None:
                            previous = foreground_window_ref or previous_window_ref
                        elif (current_window["hwnd"], current_window["pid"]) != foreground_window_ref:
                            previous = foreground_window_ref or previous_window_ref
                        else:
                            previous = previous_window_ref
                    matches = [window for window in windows if previous == (window["hwnd"], window["pid"])]
                    target = None
                else:
                    target = next((key for key, aliases in WINDOW_APP_ALIASES.items() if any(alias in command for alias in aliases)), None)
                    if target is None:
                        speak("切り替えるアプリを特定できませんでした。")
                        return True
                    matches = [window for window in windows if window_matches_app(window, target)]
                if not matches:
                    if target and target != "explorer":
                        pending_window_launch = target
                        speak("そのアプリは現在開いていません。起動しますか？")
                    else:
                        speak("戻る対象のウィンドウが見つかりませんでした。")
                elif activate_existing_window(matches[0]):
                    record_operation("window_activated", "application", matches[0]["process_name"])
                    speak(window_app_name(matches[0]) + "に切り替えました。")
                else:
                    speak("Windowsが画面の切り替えを許可しませんでした。")
    except Exception as e:
        debug_log(f"[WINDOWS] state command failed: {type(e).__name__}")
        speak("Windowsの状態を確認、または操作できませんでした。")
    return True

def get_settings_hwnd():

    powershell_script = r'''
$processes =
    Get-Process -Name SystemSettings
    -ErrorAction SilentlyContinue

foreach ($process in $processes) {

    try {

        if ($process.MainWindowHandle -ne 0) {

            Write-Output
                $process.MainWindowHandle

            exit 0
        }

    } catch {}
}

exit 1
'''

    for _ in range(12):

        try:

            result = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    powershell_script
                ],
                capture_output=True,
                text=True,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW
                )
            )

            output = result.stdout.strip()

            if output:

                try:

                    hwnd = int(output)

                    if hwnd != 0:
                        details = get_window_details(hwnd)
                        debug_log(f"get_settings_hwnd取得: hwnd={hwnd}, details={details!r}")
                        return hwnd

                except ValueError:

                    pass

        except Exception as e:

            print(
                "設定ウィンドウ検索エラー:",
                e
            )

        time.sleep(0.5)

    debug_log("get_settings_hwnd取得失敗: HWNDなし")
    return None


def get_window_details(hwnd):

    details = {"hwnd": hwnd, "pid": None, "title": None, "class": None, "is_window": False}
    try:
        user32 = ctypes.windll.user32
        details["is_window"] = bool(user32.IsWindow(hwnd))
        process_id = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        details["pid"] = process_id.value
        title_length = user32.GetWindowTextLengthW(hwnd)
        title_buffer = ctypes.create_unicode_buffer(title_length + 1)
        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        details["title"] = title_buffer.value
        class_buffer = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_buffer, len(class_buffer))
        details["class"] = class_buffer.value
    except Exception as e:
        details["error"] = repr(e)
    return details


def get_calculator_hwnd(timeout=8):

    try:
        import win32gui
        import win32process
    except Exception as e:
        debug_log(f"電卓 HWND検索: win32gui初期化失敗={e!r}")
        return None

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        matches = []

        def collect(hwnd, _):
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                title = win32gui.GetWindowText(hwnd)
                if "電卓" not in title and "calculator" not in title.lower():
                    return True
                _, process_id = win32process.GetWindowThreadProcessId(hwnd)
                try:
                    process_name = psutil.Process(process_id).name()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    process_name = None
                matches.append((hwnd, process_id, title, process_name))
            except Exception as e:
                debug_log(f"電卓 HWND候補確認エラー: hwnd={hwnd!r}, error={e!r}")
            return True

        try:
            win32gui.EnumWindows(collect, None)
        except Exception as e:
            debug_log(f"電卓 HWND列挙エラー: {e!r}")
            return None

        if matches:
            hwnd, process_id, title, process_name = matches[0]
            details = get_window_details(hwnd)
            details["process_name"] = process_name
            debug_log(f"get_calculator_hwnd取得: details={details!r}")
            return hwnd
        time.sleep(0.25)

    debug_log("get_calculator_hwnd取得失敗: timeout後も電卓ウィンドウなし")
    return None


def open_settings():

    try:

        os.startfile(
            "ms-settings:"
        )

        time.sleep(2)

        hwnd = get_settings_hwnd()

        remember_opened(
            "settings",
            "ms-settings:",
            hwnd
        )

        if hwnd:
            speak("設定を開きました。")
        else:
            speak("設定の起動を確認できませんでした。")

        print(
            "設定 HWND:",
            hwnd
        )

        return True

    except Exception as e:

        print(
            "設定起動エラー:",
            e
        )

        try:

            subprocess.Popen(
                [
                    "explorer.exe",
                    "ms-settings:"
                ],
                creationflags=(
                    subprocess.CREATE_NO_WINDOW
                )
            )

            time.sleep(2)

            hwnd = get_settings_hwnd()

            remember_opened(
                "settings",
                "ms-settings:",
                hwnd
            )

            if hwnd:
                speak("設定を開きました。")
            else:
                speak("設定の起動を確認できませんでした。")

            return True

        except Exception as e2:

            print(
                "設定予備起動エラー:",
                e2
            )

            speak(
                "設定を開けませんでした。"
            )

            return False


def close_settings():

    debug_log(
        "close_settings開始: "
        f"last_opened_type={last_opened_type!r}, "
        f"last_opened_target={last_opened_target!r}, "
        f"last_opened_hwnd={last_opened_hwnd!r}"
    )

    if last_opened_type == "settings":

        if last_opened_hwnd:

            if close_window_by_hwnd(
                last_opened_hwnd,
                context="設定 close_settings 保存HWND"
            ):

                clear_opened()

                speak(
                    "設定を閉じました。"
                )
                debug_log("設定 close_settings最終結果: 閉じた(保存HWND)")

                return True

    hwnd = get_settings_hwnd()

    if hwnd:

        if close_window_by_hwnd(
            hwnd,
            context="設定 close_settings 再取得HWND"
        ):

            clear_opened()

            speak(
                "設定を閉じました。"
            )
            debug_log("設定 close_settings最終結果: 閉じた(再取得HWND)")

            return True

    try:

        debug_log("設定 close_settings: Stop-Processフォールバックへ進む")

        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                (
                    "Get-Process "
                    "-Name SystemSettings "
                    "-ErrorAction "
                    "SilentlyContinue "
                    "| Stop-Process"
                )
            ],
            capture_output=True,
            text=True,
            creationflags=(
                subprocess.CREATE_NO_WINDOW
            )
        )
        debug_log("設定 Stop-Processフォールバック: subprocess.run完了")

        time.sleep(1)

        if get_settings_hwnd() is None:

            clear_opened()

            speak(
                "設定を閉じました。"
            )
            debug_log("設定 close_settings最終結果: 閉じた(Stop-Process後HWNDなし)")

            return True

    except Exception as e:

        print(
            "設定終了エラー:",
            e
        )

    speak(
        "設定を閉じられませんでした。"
    )
    debug_log("設定 close_settings最終結果: 閉じなかった")

    return False


# =========================================================
# メモ帳
# =========================================================

def open_notepad():

    try:

        debug_log("open_notepad開始")

        subprocess.Popen(
            ["notepad.exe"],
            creationflags=(
                subprocess.CREATE_NO_WINDOW
            )
        )

        time.sleep(1)

        remember_opened(
            "notepad",
            "notepad"
        )
        debug_log(
            "open_notepad記録後: "
            f"last_opened_type={last_opened_type!r}, "
            f"last_opened_target={last_opened_target!r}, "
            f"last_opened_hwnd={last_opened_hwnd!r}, "
            f"active_target={active_target!r}, tracked_targets={tracked_targets!r}"
        )

        speak(
            "メモ帳を開きました。"
        )

    except Exception as e:

        print(
            "メモ帳エラー:",
            e
        )

        speak(
            "メモ帳を開けませんでした。"
        )


def close_notepad():

    try:

        subprocess.run(
            [
                "taskkill",
                "/IM",
                "notepad.exe"
            ],
            capture_output=True,
            text=True,
            creationflags=(
                subprocess.CREATE_NO_WINDOW
            )
        )

        clear_opened()

        speak(
            "メモ帳を閉じました。"
        )

    except Exception as e:

        print(
            "メモ帳終了エラー:",
            e
        )

        speak(
            "メモ帳を閉じられませんでした。"
        )


# =========================================================
# 電卓
# =========================================================

def open_calculator():

    try:

        subprocess.Popen(
            ["calc.exe"],
            creationflags=(
                subprocess.CREATE_NO_WINDOW
            )
        )

        time.sleep(1)
        hwnd = get_calculator_hwnd()

        remember_opened(
            "calculator",
            "calculator",
            hwnd
        )
        details = get_window_details(hwnd) if hwnd else None
        debug_log(
            "open_calculator記録後: "
            f"hwnd={hwnd!r}, details={details!r}, "
            f"active_target={active_target!r}, tracked_targets={tracked_targets!r}"
        )

        if hwnd:
            speak("電卓を開きました。")
        else:
            speak("電卓の起動を確認できませんでした。")

    except Exception as e:

        print(
            "電卓エラー:",
            e
        )

        speak(
            "電卓を開けませんでした。"
        )


def close_calculator():

    try:

        hwnd = last_opened_hwnd if last_opened_type == "calculator" else None
        if hwnd:
            details = get_window_details(hwnd)
            process_name = None
            if details.get("pid"):
                try:
                    process_name = psutil.Process(details["pid"]).name()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            title = (details.get("title") or "").lower()
            class_valid = bool(details.get("class"))
            is_calculator = (
                class_valid
                and (
                    "電卓" in (details.get("title") or "")
                    or "calculator" in title
                    or (process_name or "").lower() in ("calculatorapp.exe", "calculator.exe")
                )
            )
            details["process_name"] = process_name
            debug_log(
                f"close_calculator HWND確認: details={details!r}, "
                f"class_valid={class_valid}, is_calculator={is_calculator}"
            )
            if details.get("is_window") and is_calculator:
                if close_window_by_hwnd(hwnd, context="電卓 close_calculator 保存HWND"):
                    clear_opened()
                    speak("電卓を閉じました。")
                    debug_log("close_calculator最終結果: WM_CLOSEで閉じた")
                    return
            else:
                debug_log("close_calculator: HWNDが電卓と確認できず、WM_CLOSEを送信しない")
        else:
            debug_log(
                "close_calculator: 有効な保存HWNDなし、"
                f"last_opened_type={last_opened_type!r}, hwnd={last_opened_hwnd!r}"
            )

        app_result = subprocess.run(
            [
                "taskkill",
                "/IM",
                "CalculatorApp.exe"
            ],
            capture_output=True,
            text=True,
            creationflags=(
                subprocess.CREATE_NO_WINDOW
            )
        )
        debug_log(
            "close_calculator fallback CalculatorApp.exe: "
            f"returncode={app_result.returncode}, stdout={app_result.stdout!r}, "
            f"stderr={app_result.stderr!r}"
        )

        legacy_result = subprocess.run(
            [
                "taskkill",
                "/IM",
                "Calculator.exe"
            ],
            capture_output=True,
            text=True,
            creationflags=(
                subprocess.CREATE_NO_WINDOW
            )
        )
        debug_log(
            "close_calculator fallback Calculator.exe: "
            f"returncode={legacy_result.returncode}, stdout={legacy_result.stdout!r}, "
            f"stderr={legacy_result.stderr!r}"
        )

        time.sleep(1)
        remaining_hwnd = get_calculator_hwnd(timeout=0.5)
        if remaining_hwnd:
            details = get_window_details(remaining_hwnd)
            debug_log(f"close_calculator最終結果: 電卓ウィンドウ残存={details!r}")
            speak("電卓を閉じられませんでした。")
            return

        clear_opened()

        speak(
            "電卓を閉じました。"
        )
        debug_log("close_calculator最終結果: 電卓ウィンドウ未検出")

    except Exception as e:

        print(
            "電卓終了エラー:",
            e
        )

        speak(
            "電卓を閉じられませんでした。"
        )


# =========================================================
# Chrome
# =========================================================

def find_chrome():

    paths = [

        os.path.expandvars(
            r"%ProgramFiles%"
            r"\Google\Chrome\Application\chrome.exe"
        ),

        os.path.expandvars(
            r"%ProgramFiles(x86)%"
            r"\Google\Chrome\Application\chrome.exe"
        ),

        os.path.expandvars(
            r"%LocalAppData%"
            r"\Google\Chrome\Application\chrome.exe"
        )
    ]

    for path in paths:

        if os.path.isfile(path):

            return path

    return None


def open_chrome():

    chrome = find_chrome()

    if not chrome:

        speak(
            "Chromeが"
            "見つかりませんでした。"
        )

        return

    try:

        subprocess.Popen(
            [chrome],
            creationflags=(
                subprocess.CREATE_NO_WINDOW
            )
        )

        remember_opened(
            "chrome",
            chrome
        )

        speak(
            "Chromeを開きました。"
        )

    except Exception as e:

        print(
            "Chromeエラー:",
            e
        )

        speak(
            "Chromeを開けませんでした。"
        )


def close_chrome():

    try:

        subprocess.run(
            [
                "taskkill",
                "/IM",
                "chrome.exe"
            ],
            capture_output=True,
            text=True,
            creationflags=(
                subprocess.CREATE_NO_WINDOW
            )
        )

        for entry in list(tracked_targets):
            if entry.get("type") in ("chatgpt", "google", "youtube", "browser", "chrome") and entry is not active_target:
                tracked_targets.remove(entry)
                record_operation("closed", entry.get("type"), entry.get("target"))
        clear_opened()

        speak(
            "Chromeを閉じました。"
        )

    except Exception as e:

        print(
            "Chrome終了エラー:",
            e
        )

        speak(
            "Chromeを閉じられませんでした。"
        )


def chrome_window_handles():

    import win32gui
    import win32process

    handles = set()

    def collect(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if win32gui.GetClassName(hwnd) != "Chrome_WidgetWin_1":
                return True
            _, process_id = win32process.GetWindowThreadProcessId(hwnd)
            if psutil.Process(process_id).name().lower() == "chrome.exe":
                handles.add(hwnd)
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
            pass
        return True

    win32gui.EnumWindows(collect, None)
    return handles


def open_tracked_site(name, url, target_type, announce=True):
    """Open a site in its own Chrome app window so only that window can close."""
    chrome = find_chrome()
    debug_log(f"[BROWSER] start name={name!r} url={url!r} target_type={target_type!r} chrome={chrome!r}")
    if not chrome:
        debug_log(f"[BROWSER] {name}: Chrome missing; using webbrowser fallback")
        try:
            fallback_result = webbrowser.open(url)
            debug_log(f"[BROWSER] {name}: webbrowser.open result={fallback_result!r}")
            if not fallback_result:
                raise RuntimeError("既定ブラウザーがURLを受け付けませんでした")
            debug_log(f"{name}既定ブラウザーへの要求送信済み、実ウィンドウ未確認: url={url!r}")
            speak(name + "の起動を確認できませんでした。")
            return False
        except Exception as e:
            print(name + "起動エラー:", e)
            speak(name + "を開けませんでした。")
            return False

    try:
        before = chrome_window_handles()
        debug_log(f"[BROWSER] {name}: pre-launch Chrome HWNDs={before!r}")
        process = subprocess.Popen(
            [chrome, "--new-window", "--app=" + url],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        debug_log(f"[BROWSER] {name}: Popen succeeded pid={process.pid!r}")

        deadline = time.monotonic() + 12
        hwnd = None
        while time.monotonic() < deadline:
            created = chrome_window_handles() - before
            if created:
                hwnd = next(iter(created))
                break
            time.sleep(0.2)

        if not hwnd:
            debug_log(f"[BROWSER] {name}: no new Chrome HWND detected within 12 seconds")
            raise RuntimeError("Chromeの専用ウィンドウを特定できませんでした")

        debug_log(f"[BROWSER] {name}: detected new Chrome HWND={hwnd!r}")
        remember_opened(target_type, url, hwnd)
        if announce:
            speak(name + "を開きました。")
        return True
    except Exception as e:
        debug_log(f"[BROWSER] {name}: Chrome launch/window detection exception={e!r}")
        print(name + "起動エラー:", e)
        debug_log(f"[BROWSER] {name}: Chrome launch/window verification failed; entering fallback")
        # Preserve the original webbrowser-based opening behavior as a fallback.
        try:
            fallback_result = webbrowser.open(url)
            debug_log(f"[BROWSER] {name}: fallback webbrowser.open result={fallback_result!r}")
            if not fallback_result:
                raise RuntimeError("既定ブラウザーがURLを受け付けませんでした")
            debug_log(f"{name}予備起動要求送信済み、実ウィンドウ未確認: url={url!r}")
            speak(name + "の起動を確認できませんでした。")
            return False
        except Exception as fallback_error:
            debug_log(f"[BROWSER] {name}: fallback exception={fallback_error!r}")
            print(name + "予備起動エラー:", fallback_error)
            speak(name + "を開けませんでした。")
            return False


def open_chatgpt():

    return open_tracked_site(
        "ChatGPT",
        "https://chatgpt.com/",
        "chatgpt"
    )


def close_target_entry(entry):

    if not entry:
        return False
    hwnd = entry.get("hwnd")
    if not hwnd or not close_window_by_hwnd(hwnd):
        speak("対象のウィンドウを特定して閉じられませんでした。")
        return False

    if entry is active_target:
        clear_opened()
    else:
        try:
            tracked_targets.remove(entry)
        except ValueError:
            pass
        record_operation("closed", entry.get("type"), entry.get("target"))
    speak("閉じました。")
    return True


def close_named_site(target_type):

    for entry in reversed(tracked_targets):
        if entry.get("type") == target_type:
            return close_target_entry(entry)
    if active_target and active_target.get("type") == target_type:
        return close_target_entry(active_target)
    speak("JARVISが開いた対象のウィンドウが見つかりません。")
    return False


# =========================================================
# Google
# =========================================================

def open_google():
    debug_log("[COMMAND] open_google called")
    result = open_tracked_site("Google", "https://www.google.com/", "google")
    debug_log(f"[COMMAND] open_google returned result={result!r}")
    return result


# =========================================================
# YouTube
# =========================================================

def open_youtube():
    debug_log("[COMMAND] open_youtube called")
    result = open_tracked_site("YouTube", "https://www.youtube.com/", "youtube")
    debug_log(f"[COMMAND] open_youtube returned result={result!r}")
    return result


# =========================================================
# Google検索
# =========================================================

def google_search(
    keyword
):

    url = (
        "https://www.google.com/search?q="
        + urllib.parse.quote(keyword)
    )

    if open_tracked_site("Google", url, "google", announce=False):
        speak(f"{keyword}を検索しました。")


# =========================================================
# YouTube検索
# =========================================================

def youtube_search(
    keyword
):

    url = (
        "https://www.youtube.com/results?"
        "search_query="
        + urllib.parse.quote(keyword)
    )

    if open_tracked_site("YouTube", url, "youtube", announce=False):
        speak(f"YouTubeで{keyword}を検索しました。")


# =========================================================
# コマンド文字列を整理
# =========================================================

def normalize_command(
    text
):

    if not text:

        return ""

    return (
        text
        .replace(" ", "")
        .replace("　", "")
        .replace("。", "")
        .replace("、", "")
        .replace("！", "")
        .replace("!", "")
        .replace("？", "")
        .replace("?", "")
        .strip()
        .lower()
    )


# =========================================================
# 最後に開いたものを閉じる
# =========================================================

def close_last_opened():

    if last_opened_type is None:

        speak(
            "閉じる対象がありません。"
        )

        return

    # -----------------------------------------
    # フォルダ
    # -----------------------------------------

    if last_opened_type == "folder":

        if last_opened_hwnd:

            if close_window_by_hwnd(
                last_opened_hwnd
            ):

                clear_opened()

                speak(
                    "閉じました。"
                )

                return

        speak(
            "フォルダのウィンドウを"
            "閉じられませんでした。"
        )

        return

    # -----------------------------------------
    # 設定
    # -----------------------------------------

    if last_opened_type == "settings":

        close_settings()

        return

    # -----------------------------------------
    # メモ帳
    # -----------------------------------------

    if last_opened_type == "notepad":

        close_notepad()

        return

    # -----------------------------------------
    # 電卓
    # -----------------------------------------

    if last_opened_type == "calculator":

        close_calculator()

        return

    # -----------------------------------------
    # Chrome
    # -----------------------------------------

    if last_opened_type == "chrome":

        close_chrome()

        return

    # -----------------------------------------
    # 追跡したWebアプリ窓
    # -----------------------------------------

    if last_opened_type in ("chatgpt", "google", "youtube", "browser"):

        if active_target and active_target.get("hwnd"):
            close_target_entry(active_target)
        else:
            speak("対象サイトの専用ウィンドウを特定できません。")

        return

    # -----------------------------------------
    # ブラウザ
    # -----------------------------------------

    if last_opened_type == "browser":

        speak(
            "ブラウザを閉じるには"
            "Chromeを閉じてと言ってください。"
        )

        return

    speak(
        "そのウィンドウはまだ"
        "閉じる機能に対応していません。"
    )


# =========================================================
# 音声を聞く
# =========================================================

def listen(timeout=1):

    try:

        with sr.Microphone() as source:

            audio = recognizer.listen(
                source,
                timeout=timeout,
                phrase_time_limit=PHRASE_TIME_LIMIT
            )

        text = jarvis_stt.recognize(
            audio,
            recognizer,
            client=client,
            language="ja-JP"
        )

        text = text.strip()

        if text:

            print(
                "あなた：" + text
            )

        return text

    except sr.WaitTimeoutError:

        return ""

    except sr.UnknownValueError:

        print(
            "音声を認識できませんでした。"
        )

        return ""

    except sr.RequestError as e:

        print(
            "音声認識サービスエラー:",
            e
        )

        return ""

    except Exception as e:

        print(
            "音声認識エラー:",
            e
        )

        return ""


def keyboard_listener():

    while True:

        try:
            text = input("入力> ").strip()
        except (EOFError, OSError):
            return
        except KeyboardInterrupt:
            return

        if text:
            keyboard_queue.put(text)


def get_next_input():

    # 読み上げ中に話しかけられた発話を優先して処理する。
    interrupted = jarvis_bargein.pop_interrupted()
    if interrupted:
        return interrupted

    try:
        return keyboard_queue.get_nowait()
    except queue.Empty:
        return listen(timeout=1)


def normalized(text):

    text = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"[\s　、。,.!！?？「」『』・〜~]", "", text)


def remove_wake_word(text):

    result = text
    for word in WAKE_WORDS:
        result = re.sub(re.escape(word), "", result, flags=re.IGNORECASE)
    return result.strip(" 、。　,，")


MEMORY_TOPIC_GROUPS = (
    ("career", ("就活", "就職", "仕事", "進路", "採用", "職場", "年収", "給料")),
    ("study", ("卒論", "論文", "研究", "大学", "専攻", "課題", "研究テーマ")),
    ("fitness", ("筋トレ", "運動", "トレーニング", "体重", "健康", "食事")),
    ("preference", ("好み", "好き", "苦手", "嫌い", "おすすめ", "希望")),
    ("project", ("プロジェクト", "開発", "制作", "作成", "取り組み", "計画")),
)


def memory_contains_sensitive_information(text):

    value = str(text or "")
    sensitive_markers = (
        "パスワード", "暗証番号", "認証情報", "資格情報", "秘密鍵",
        "apiキー", "api key", "api_key", "api-key", "アクセストークン", "access token",
        "シークレット", "secret", "password", "passcode", "private key", "token", "credential"
    )
    if any(marker in value.lower() for marker in sensitive_markers):
        return True
    return bool(re.search(
        r"(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16})",
        value
    ))


def store_long_term_memory(fact):

    fact = str(fact or "").strip(" 、。！! \t\r\n")
    fact = re.sub(r"(?:って|と)?覚えておいて$", "", fact)
    fact = re.sub(r"(?:って|と)$", "", fact.strip(" 、。！! \t\r\n"))
    fact = fact.strip(" 、。！! \t\r\n")
    if not fact:
        return False
    if memory_contains_sensitive_information(fact):
        speak("パスワードや認証情報は記憶に保存できません。")
        return True

    normalized_fact = normalized(fact)
    if any(
        normalized(item.get("text", "")) == normalized_fact
        for item in long_term_memories if isinstance(item, dict)
    ):
        speak("その内容はすでに覚えています。")
        return True

    long_term_memories.append({
        "text": fact,
        "saved_at": datetime.datetime.now().isoformat(timespec="seconds")
    })
    save_json(MEMORY_FILE, long_term_memories)
    speak("覚えておきます。")
    return True


def remember_important_fact(user_input):

    text = str(user_input or "").strip()
    compact = normalized(text)
    if not text or memory_contains_sensitive_information(text):
        return False
    if any(marker in compact for marker in (
        "覚えてる", "覚えている", "覚えてます", "思い出して", "何", "誰", "どんな",
        "いつ", "どこ", "どれ", "教えて", "ですか", "ますか", "?", "？"
    )):
        return False

    # Automatically retain only durable, personally relevant statements.
    # Short-lived feelings and ordinary commands do not meet these markers.
    durable_markers = (
        "したい", "予定", "目標", "希望", "志望", "研究", "取り組んで",
        "住んで", "働いて", "好き", "苦手", "アレルギー", "継続", "いつも"
    )
    personal_markers = (
        "私は", "私が", "私の", "僕は", "僕が", "僕の", "俺は", "俺が", "俺の",
        "自分は", "自分の", "卒論", "研究テーマ", "プロジェクト", "就活", "進路"
    )
    if len(compact) < 8:
        return False
    if not any(marker in compact for marker in durable_markers):
        return False
    if not any(marker in compact for marker in personal_markers):
        return False

    return store_long_term_memory(text)


def find_relevant_memories(user_input, limit=3):

    query = normalized(user_input)
    if not query or not isinstance(long_term_memories, list):
        return []

    stop_terms = ("覚えて", "覚えてる", "覚えている", "俺の", "私の", "自分の", "について", "教えて", "こと", "今日", "天気", "明日", "昨日")
    query_terms = [
        term for term in re.findall(r"[a-z0-9]+|[一-龯々〆ヵヶ]{2,}|[ァ-ヶー]{2,}", query)
        if len(term) >= 2 and term not in stop_terms
    ]
    query_topics = {
        name for name, words in MEMORY_TOPIC_GROUPS
        if any(word in query for word in words)
    }
    ranked = []
    for index, item in enumerate(long_term_memories):
        if not isinstance(item, dict) or not item.get("text"):
            continue
        fact = str(item["text"])
        fact_compact = normalized(fact)
        if memory_contains_sensitive_information(fact):
            continue

        score = sum(2 for term in query_terms if term in fact_compact or fact_compact in term)
        fact_topics = {
            name for name, words in MEMORY_TOPIC_GROUPS
            if any(word in fact_compact for word in words)
        }
        if query_topics & fact_topics:
            score += 4
        if score > 0:
            ranked.append((score, index, item))

    ranked.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [item for _, _, item in ranked[:max(1, limit)]]


def remember_explicitly(user_input):

    compact = normalized(user_input)
    if any(word in compact for word in ("記憶を消して", "覚えたことを消して", "記憶を忘れて")):
        long_term_memories.clear()
        save_json(MEMORY_FILE, long_term_memories)
        speak("保存していた記憶を消しました。")
        return True

    match = re.search(
        r"(?:今後も|今後は|これからも)?(?:覚えておいて|覚えて|記憶して|忘れないで)(?:ください)?[。！!]*$",
        user_input
    )
    if match:
        fact = user_input[:match.start()].strip(" 、。！! ")
    else:
        match = re.match(
            r"^(?:(?:これを?|今後も|今後は|これからも)\s*)?(?:覚えておいて|覚えて|記憶して)[、,：:]?(.*)$",
            user_input
        )
        if not match:
            return False
        fact = match.group(1).strip(" 、。！! ")

    if not fact:
        speak("覚えておく内容を続けて話してください。")
        return True

    return store_long_term_memory(fact)


def ask_ai(user_input, search_web=False, research_mode=False):

    if client is None:
        return "AIに接続できません。OPENAI_API_KEYを設定してから再起動してください。"

    conversation_history.append({"role": "user", "content": user_input})
    conversation_history[:] = conversation_history[-MAX_HISTORY_MESSAGES:]

    recent_actions = [
        f"{event.get('action')}:{event.get('target_type')} {event.get('target') or ''}"
        for event in operation_history[-12:]
        if event.get("action") in ("opened", "closed", "search")
    ]
    relevant_memories = find_relevant_memories(user_input)
    if research_mode and is_research_followup(user_input) and not relevant_memories:
        previous_question = next(
            (item.get("content", "") for item in reversed(conversation_history[:-1])
             if item.get("role") == "user"),
            ""
        )
        relevant_memories = find_relevant_memories(previous_question)
    memory_context = json.dumps(
        [{"text": item.get("text", ""), "saved_at": item.get("saved_at", "")}
         for item in relevant_memories],
        ensure_ascii=False
    ) if relevant_memories else "該当なし"
    instructions = (
        "あなたは日本語で自然に会話するWindowsアシスタントJARVISです。"
        "会話履歴を踏まえ、短く話しやすい回答をしてください。"
        "直近の会話履歴から現在の話題、対象人物・会社・候補、直前の回答を把握してください。"
        "『その中』『それ』『身長は？』『出演作品は？』など主語を省いた続きの質問は、"
        "履歴上もっとも自然な対象に結びつけて答えてください。"
        "参照先が複数あり特定できない場合は、推測せず短く確認してください。"
        "『ありがとう』『了解』『はい』などの相づちには自然に応じ、依頼されていない検索や操作を始めないでください。"
        "PC操作は対応済みの音声コマンドで実行されます。実行できない操作をできたと言わないでください。\n"
        "質問に関連する保存済み長期記憶だけを以下に示します。これ以外の情報を記憶していると装わず、"
        "該当がなければ、直近の会話履歴で確認できる情報と保存済み記憶を区別してください。\n"
        "関連する保存済み長期記憶: " + memory_context
        + "\n最近のアプリ・Web操作: "
        + (" / ".join(recent_actions) or "なし")
    )

    if search_web or research_mode:
        instructions += "\n調査基準日時（PCの現地時刻）: " + datetime.datetime.now().isoformat(timespec="seconds")
        instructions += (
            "\n調査・比較モードです。直近の会話と今回の関連記憶から、対象・地域・予算・時期・"
            "必須条件・優先順位を整理してください。存在しないユーザー条件を作らないでください。"
            "調査可能なら開始し、結論を大きく左右する条件や比較対象が不明な場合だけ確認してください。"
            "比較やおすすめを求められた場合は、可能なら複数候補と複数の独立した情報源を確認し、"
            "公式情報を優先して同じ基準で比較してください。単純な事実確認では不要な候補を増やさないでください。"
            "価格・給与・所在地・休日など必要な項目を整理し、必須条件に合わない候補は除外するか、"
            "条件外である理由を明記してください。未確認の条件は満たしていると扱わないでください。"
            "確認できた事実と条件に基づく評価を区別し、数値や出典を作らず、不明点は確認できないと伝えてください。"
            "結論ではおすすめ順、理由、注意点を自然な日本語で簡潔に説明し、出典リンクを回答に残してください。"
            "続きの質問では直前の候補と条件を維持し、履歴にある比較材料を利用してください。"
        )

    try:
        request = dict(
            model="gpt-5.6-luna",
            instructions=instructions,
            input=conversation_history,
            store=False
        )
        if search_web:
            request["tools"] = [{"type": "web_search"}]
            request["tool_choice"] = "required"
            request["instructions"] += (
                "\nこの依頼ではWeb検索を必ず実行してください。検索結果に根拠がない場合は、"
                "知識だけで補わず、情報を取得できなかったと伝えてください。"
                "現在の日時を基準に、求人・価格・在庫・営業時間など変動する情報の更新日や適用時期を確認してください。"
                "比較調査では必要に応じて候補ごとの追加検索を行い、情報源が少ない場合はその限界を明記してください。"
            )
        response = client.responses.create(**request)
        answer = (response.output_text or "").strip()
        if not answer:
            answer = "すみません、回答を取得できませんでした。"
        conversation_history.append({"role": "assistant", "content": answer})
        conversation_history[:] = conversation_history[-MAX_HISTORY_MESSAGES:]
        save_json(HISTORY_FILE, conversation_history)
        record_operation(
            "search" if search_web else "assistant_reply",
            active_target.get("type") if active_target else None,
            active_target.get("target") if active_target else None,
            details=user_input
        )
        return answer
    except Exception as e:
        if conversation_history and conversation_history[-1].get("role") == "user":
            conversation_history.pop()
        print("AIエラー:", e)
        return "AIとの通信でエラーが発生しました。ネット接続、APIキー、利用モデルを確認してください。"


def chatgpt_mentioned(text):

    command = normalized(text)
    aliases = (
        "chatgpt",
        "チャットgpt",
        "チャットジーピーティー",
        "ちゃっとじーぴーてぃー"
    )
    return any(alias in command for alias in aliases)


def is_close_request(text):

    command = normalized(text)
    return any(word in command for word in ("閉じて", "閉めて", "終了して", "閉じる", "閉める"))


def is_close_all_request(text):

    command = normalized(text)
    return any(word in command for word in ("全部", "全て")) and is_close_request(command)


def is_shutdown_request(text):

    command = normalized(text)
    if any(command.endswith(phrase) for phrase in (
        "シャットダウンしてください", "シャットダウンして", "シャットダウンしといて",
        "シャットダウンする"
    )):
        return True

    if re.search(r"(?:pc|パソコン)(?:を)?(?:終了|シャットダウン)(?:してください|して|する)$", command):
        return True

    return any(command.endswith(phrase) for phrase in (
        "電源を切ってください", "電源を切って", "電源切ってください", "電源切って",
        "電源を落として", "電源落として"
    ))


def request_shutdown_confirmation(text):

    global shutdown_confirmation_pending

    shutdown_confirmation_pending = True
    record_operation(
        "shutdown_requested", "system", "shutdown",
        details={"utterance": text, "status": "confirmation_pending"}
    )
    debug_log(f"[SHUTDOWN] confirmation requested: {text!r}")
    speak("PCをシャットダウンします。本当によろしいですか？")


def handle_shutdown_confirmation(text, preserve_pending=False):

    global shutdown_confirmation_pending

    if not shutdown_confirmation_pending:
        return False

    command = normalized(text)
    cancel_phrases = (
        "いいえ", "やめて", "キャンセル", "やっぱりやめて", "中止",
        "取り消し", "やめます"
    )
    yes_phrases = (
        "はい", "はいお願いします", "お願いします", "実行", "実行して",
        "そうして", "大丈夫", "大丈夫です", "了解", "了解です"
    )

    if any(phrase in command for phrase in cancel_phrases):
        shutdown_confirmation_pending = False
        record_operation(
            "shutdown_cancelled", "system", "shutdown",
            details={"utterance": text, "reason": "user_cancelled"}
        )
        debug_log(f"[SHUTDOWN] cancelled by user: {text!r}")
        speak("シャットダウンをキャンセルしました。")
        return True

    if command in yes_phrases:
        shutdown_confirmation_pending = False
        record_operation(
            "shutdown_confirmed", "system", "shutdown",
            details={"utterance": text}
        )
        speak("シャットダウンします。")
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        shutdown_exe = os.path.join(system_root, "System32", "shutdown.exe")
        shutdown_command = [shutdown_exe, "/s", "/t", "0"]
        try:
            subprocess.Popen(
                shutdown_command,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            record_operation(
                "shutdown_executed", "system", "shutdown",
                details={"command": shutdown_command, "force": False}
            )
            debug_log("[SHUTDOWN] shutdown.exe started without force option")
        except Exception as e:
            record_operation(
                "shutdown_failed", "system", "shutdown",
                details={"error": repr(e)}
            )
            debug_log(f"[SHUTDOWN] execution failed: {e!r}")
            speak("シャットダウンを開始できませんでした。")
        return True

    # Do not leave a stale confirmation that could turn an unrelated later
    # "はい" into a shutdown. Let this utterance continue through normal routing.
    if preserve_pending:
        debug_log(f"[SHUTDOWN] unrelated clause during compound command; confirmation remains pending: {text!r}")
        return False

    shutdown_confirmation_pending = False
    record_operation(
        "shutdown_cancelled", "system", "shutdown",
        details={"utterance": text, "reason": "unrelated_utterance"}
    )
    debug_log(f"[SHUTDOWN] pending confirmation cleared by unrelated input: {text!r}")
    return False


def is_open_request(text):

    command = normalized(text)
    return any(word in command for word in ("開いて", "開けて", "開く", "起動して", "起動する", "開け"))


def is_repeat_open_request(text):

    command = normalized(text)
    return any(word in command for word in (
        "もう一回開いて", "もう一度開いて", "もう一回開けて",
        "もう一度開けて", "さっきのを開いて", "さっきのやつ開いて",
        "もう一回起動して", "もう一度起動して", "再度開いて"
    ))


def parse_timer_duration(text):

    command = normalized(text)
    if "後" not in command:
        return None
    if not any(word in command for word in ("教えて", "知らせて", "タイマー", "アラーム")):
        return None

    parts = re.findall(r"(\d+)(時間|分|秒)", command)
    if not parts:
        return None

    multipliers = {"時間": 3600, "分": 60, "秒": 1}
    seconds = sum(int(value) * multipliers[unit] for value, unit in parts)
    if seconds <= 0:
        return None

    duration_text = "".join(f"{int(value)}{unit}" for value, unit in parts)
    return seconds, duration_text


def timer_expired(generation):

    global active_timer

    with timer_lock:
        if generation != active_timer_generation:
            return
        active_timer = None

    debug_log(f"[TIMER] expired generation={generation}; queued notification")
    keyboard_queue.put(TIMER_NOTIFICATION)


def start_timer(seconds, duration_text):

    global active_timer, active_timer_generation

    if seconds <= 0:
        return False

    with timer_lock:
        if active_timer is not None:
            active_timer.cancel()

        active_timer_generation += 1
        generation = active_timer_generation
        timer = threading.Timer(seconds, timer_expired, args=(generation,))
        timer.daemon = True
        active_timer = timer
        timer.start()

    debug_log(
        f"[TIMER] started duration={duration_text!r}, seconds={seconds}, "
        f"generation={generation}"
    )
    return True


def cancel_active_timer():

    global active_timer, active_timer_generation

    with timer_lock:
        if active_timer is None:
            return False

        active_timer_generation += 1
        active_timer.cancel()
        active_timer = None

    debug_log("[TIMER] cancelled")
    return True


def handle_timer_command(text):

    command = normalized(text)
    if any(phrase in command for phrase in (
        "タイマーをキャンセル", "タイマーキャンセル", "タイマーを止め", "タイマー停止"
    )):
        if cancel_active_timer():
            speak("タイマーをキャンセルしました。")
        else:
            speak("動作中のタイマーはありません。")
        return True

    parsed = parse_timer_duration(text)
    if not parsed:
        return False

    seconds, duration_text = parsed
    if start_timer(seconds, duration_text):
        speak(f"{duration_text}後にお知らせします。", source="timer")
    return True


def handle_timer_notification(item):

    if item is not TIMER_NOTIFICATION:
        return False

    debug_log("[TIMER] notification handled by main loop; calling existing speak()")
    speak("時間になりました。", source="timer")
    debug_log("[TIMER] notification returned from existing speak()")
    return True


def split_compound_command(text):

    # Split explicit Japanese sequencing words first.
    clauses = []
    for part in re.split(r"[、，,;；]+|それから|そして|次に", text):
        part = part.strip()
        if not part:
            continue

        # Also accept commands joined as 「開いてから」「下げてから」.
        cursor = 0
        for match in re.finditer(
            r"(開いて|開けて|開く|起動して|閉じて|閉めて|上げて|下げて|して)から",
            part
        ):
            clause = (part[cursor:match.start()] + match.group(1)).strip()
            if clause:
                clauses.append(clause)
            cursor = match.end()
        remainder = part[cursor:].strip()
        if remainder:
            clauses.append(remainder)

    # Speech recognition may omit punctuation, e.g. 「YouTubeを開いて音量を20にして」.
    command_start = (
        r"youtube|ユーチューブ|ゆーちゅーぶ|google|グーグル|ぐーぐる|"
        r"chatgpt|チャットgpt|チャットジーピーティー|メモ帳|電卓|設定|セッティング|"
        r"chrome|クローム|シャットダウン|電源|音量|ミュート|消音|デスクトップ|ダウンロード|ドキュメント|"
        r"何時|何日|今日|曜日|pcの状態|cpu|メモリ|空き容量|スクショ|スクリーンショット|バッテリー|もう一回|もう一度"
    )
    action_boundary = re.compile(
        r"(?:起動して|シャットダウンしてください|シャットダウンして|電源を切って|電源切って|"
        r"電源を落として|終了して|検索して|調べて|探して|開いて|開けて|閉じて|閉めて|"
        r"上げて|下げて|切り替えて|戻って|撮って|とって|にして|して|開く|終了)(?=\s*(?:" + command_start + r"))",
        re.IGNORECASE
    )
    direct_clauses = []
    for clause in clauses:
        cursor = 0
        for match in action_boundary.finditer(clause):
            current = clause[cursor:match.end()].strip()
            if current:
                direct_clauses.append(current)
            cursor = match.end()
        remainder = clause[cursor:].strip()
        if remainder:
            direct_clauses.append(remainder)
    clauses = direct_clauses

    if len(clauses) < 2:
        return []

    action_words = (
        "開いて", "開けて", "開く", "起動", "閉じて", "閉めて", "閉じる",
        "終了して", "シャットダウン", "電源を切", "電源を落", "音量",
        "音を大きく", "音大きく", "ミュート", "消音",
        "検索", "調べて", "調べる", "探して", "探す", "何時", "何日",
        "曜日", "pcの状態", "cpu", "メモリ使用率", "バッテリー",
        "教えて", "説明して", "答えて", "スクショ", "スクリーンショット",
        "空き容量", "使用率", "切り替えて", "戻って", "残して"
    )
    if not all(any(word in normalized(clause) for word in action_words) for clause in clauses):
        return []
    return clauses


def process_compound_command(text):

    clauses = split_compound_command(text)
    debug_log(f"[COMPOUND] full_text={text!r}; clauses={clauses!r}")
    if not clauses:
        debug_log("[COMPOUND] no split; continuing through single-command path")
        return False

    debug_log(f"複数命令を順番に実行: clauses={clauses!r}")
    for index, clause in enumerate(clauses, start=1):
        debug_log(f"[COMPOUND] dispatch {index}/{len(clauses)} to process_command: {clause!r}")
        process_command(clause, _compound_dispatch=True)
        debug_log(f"[COMPOUND] returned from process_command {index}/{len(clauses)}: {clause!r}")
    return True


def pending_target_type(text):

    command = normalized(text)
    if chatgpt_mentioned(text):
        return "chatgpt"
    if any(name in command for name in ("youtube", "ユーチューブ", "ゆーちゅーぶ")):
        return "youtube"
    if any(name in command for name in ("google", "グーグル", "ぐーぐる")):
        return "google"
    if "メモ帳" in command:
        return "notepad"
    if "電卓" in command:
        return "calculator"
    if "設定" in command or "セッティング" in command:
        return "settings"
    if "chrome" in command or "クローム" in command:
        return "chrome"
    return None


def run_pending_action(action, target_type):

    if action == "close":
        if target_type in ("youtube", "google", "chatgpt"):
            close_named_site(target_type)
        elif target_type == "notepad":
            close_notepad()
        elif target_type == "calculator":
            close_calculator()
        elif target_type == "settings":
            close_settings()
        elif target_type == "chrome":
            close_chrome()
        return

    if target_type == "youtube":
        open_youtube()
    elif target_type == "google":
        open_google()
    elif target_type == "chatgpt":
        open_chatgpt()
    elif target_type == "notepad":
        open_notepad()
    elif target_type == "calculator":
        open_calculator()
    elif target_type == "settings":
        open_settings()
    elif target_type == "chrome":
        open_chrome()


def handle_pending_command(text):

    global pending_action

    if not pending_action:
        return False

    command = normalized(text)
    if any(word in command for word in ("キャンセル", "やめて", "取り消し")):
        pending_action = None
        speak("操作をキャンセルしました。")
        return True

    # A complete one-turn command still takes its normal path.
    if is_close_request(text) or is_open_request(text):
        pending_action = None
        return False

    target_type = pending_target_type(text)
    if not target_type:
        speak("対象が分かりません。何を閉じるか、または開くか教えてください。")
        return True

    action = pending_action
    pending_action = None
    debug_log(f"保留中の{action}対象を解決: target_type={target_type!r}, text={text!r}")
    run_pending_action(action, target_type)
    return True


def is_search_request(text):

    command = normalized(text)
    return any(word in command for word in ("検索", "調べて", "調べる", "探して", "探す"))


def extract_search_query(text):

    query = text
    site_aliases = (
        "ChatGPT", "チャットGPT", "チャットジーピーティー", "ちゃっとじーぴーてぃー",
        "Google", "グーグル", "YouTube", "ユーチューブ", "ゆーちゅーぶ"
    )
    for alias in site_aliases:
        query = re.sub(r"^\s*" + re.escape(alias) + r"(?:を|で)?", "", query, count=1, flags=re.IGNORECASE)
    query = re.sub(r"(?:開いて|開けて|開く|起動して|起動する)", "", query)
    query = query.lstrip(" \t\r\n　、。,:：!！?？")
    query = re.sub(r"^(?:そこで|そこでは|それで|このサイトで|そこでなら)[\s、。,:：]*", "", query)
    query = re.sub(r"^(?:を|で)\s*", "", query)
    query = re.sub(r"(?:を)?(?:検索してください|検索して|検索する|検索|調べてください|調べて|調べる|探してください|探して|探す)\s*$", "", query)
    return query.strip(" \t\r\n　、。,:：!！?？")


def is_ai_web_search_request(text):

    command = normalized(text)
    if is_search_request(command):
        return True
    if any(word in command for word in (
        "調査して", "詳しく調査", "比較して", "比べて", "おすすめ", "条件に合う"
    )):
        return True
    if ("どっち" in command or "どちら" in command) and "と" in command:
        return True
    return "最新" in command and any(
        word in command for word in ("教えて", "知りたい", "について")
    )


def is_research_followup(text):

    command = normalized(text)
    if not (command.startswith(("どっち", "どちら")) or any(word in command for word in (
        "その中", "この中", "さっきの", "先ほどの", "その会社", "この会社",
        "その商品", "その候補", "それについて", "2番目", "二番目"
    ))):
        return False
    recent_users = [
        item.get("content", "") for item in conversation_history[-8:]
        if isinstance(item, dict) and item.get("role") == "user"
    ]
    return any(is_ai_web_search_request(value) for value in recent_users) or any(
        event.get("action") == "search" and event.get("details") in recent_users
        for event in operation_history[-12:]
        if isinstance(event.get("details"), str)
    )


def extract_ai_web_search_query(text):

    query = extract_search_query(text)
    query = re.sub(r"(?:を)?(?:教えてください|教えて|知りたいです|知りたい)\s*$", "", query)
    return query.strip(" \t\r\n　、。,:：!！?？")


def handle_ai_web_search(text):

    followup = is_research_followup(text)
    if not followup and not is_ai_web_search_request(text):
        return False

    refresh = not followup or is_search_request(text) or any(
        word in normalized(text) for word in (
            "最新", "現在", "今", "今日", "今年", "募集", "採用", "求人", "価格",
            "料金", "在庫", "営業時間", "給料", "給与", "年収", "天気", "ニュース"
        )
    )
    if followup and not refresh:
        debug_log(f"[RESEARCH] followup using conversation history: text={text!r}")
        speak(ask_ai(text, research_mode=True), source="conversation")
        return True

    query = extract_ai_web_search_query(text)
    if not query:
        speak("何について調べますか？")
        return True

    debug_log(f"[WEB_SEARCH] research request query={query!r}, followup={followup!r}")
    speak("調べます。")
    answer = ask_ai(query, search_web=True, research_mode=True)
    if answer.startswith(("AIに接続できません", "AIとの通信でエラー")):
        speak("Web検索で情報を取得できませんでした。", source="conversation")
    else:
        speak(answer, source="conversation")
    return True


def handle_search_in_active_target(text):

    if not active_target or not is_search_request(text):
        return False

    target_type = active_target.get("type")
    has_reference = any(word in normalized(text) for word in ("そこで", "それで", "ここで", "それを", "今の", "さっきの"))
    if target_type not in ("chatgpt", "google", "youtube"):
        return False
    if not has_reference and not (target_type == "chatgpt" and chatgpt_mentioned(text)):
        return False

    query = extract_search_query(text)
    if not query:
        speak("何を調べるか教えてください。")
        return True

    if target_type == "chatgpt":
        speak("ChatGPTを使って調べます。")
        speak(ask_ai(query, search_web=True))
    elif target_type == "google":
        google_search(query)
    elif target_type == "youtube":
        youtube_search(query)
    return True


def reopen_target(target_type, target):

    if target_type == "chatgpt":
        return open_chatgpt()
    if target_type == "google":
        return open_tracked_site("Google", target or "https://www.google.com/", "google")
    if target_type == "youtube":
        return open_tracked_site("YouTube", target or "https://www.youtube.com/", "youtube")
    if target_type == "browser" and target:
        return open_tracked_site("ページ", target, "browser")
    if target_type == "chrome":
        open_chrome()
        return True
    if target_type == "settings":
        return open_settings()
    if target_type == "notepad":
        open_notepad()
        return True
    if target_type == "calculator":
        open_calculator()
        return True
    if target_type == "folder" and target:
        name = os.path.basename(target.rstrip("\\/")) or "フォルダー"
        open_folder(target, name)
        return True
    speak("その対象をもう一度開く処理はまだありません。")
    return False


def reopen_last_opened():

    debug_log(
        "reopen_last_opened開始: "
        f"active_target={active_target!r}, "
        f"last_opened_type={last_opened_type!r}, "
        f"last_opened_target={last_opened_target!r}, "
        f"last_opened_hwnd={last_opened_hwnd!r}, "
        f"tracked_targets={tracked_targets!r}, "
        f"last_closed_target={last_closed_target!r}"
    )

    if last_closed_target:
        target_type = last_closed_target.get("type")
        target = last_closed_target.get("target")
        debug_log(
            "reopen_last_opened選択: "
            f"type={target_type!r}, target={target!r}, "
            "理由=直前に閉じたactive_targetを優先"
        )
        return reopen_target(target_type, target)

    if active_target:
        target_type = active_target.get("type")
        target = active_target.get("target")
        debug_log(
            "reopen_last_opened選択: "
            f"type={target_type!r}, target={target!r}, 理由=active_targetが存在"
        )
        if target_type != "notepad" and any(
            entry.get("type") == "notepad" for entry in tracked_targets
        ):
            debug_log(
                "reopen_last_opened: メモ帳を選択しなかった理由="
                "active_target優先。tracked_targets内のメモ帳は"
                f"{[entry for entry in tracked_targets if entry.get('type') == 'notepad']!r}"
            )
        return reopen_target(target_type, target)

    previous = next(
        (event for event in reversed(operation_history)
         if event.get("action") in ("opened", "closed")
         and event.get("target_type") and event.get("target")),
        None
    )
    if not previous:
        debug_log("reopen_last_opened選択失敗: active_targetなし、対象履歴なし")
        speak("もう一度開く対象がありません。")
        return False
    debug_log(
        "reopen_last_opened選択: "
        f"type={previous.get('target_type')!r}, target={previous.get('target')!r}, "
        "理由=active_targetがなくoperation_historyの最後のopened/closed記録を使用。 "
        f"last_opened_type={last_opened_type!r}, tracked_targets={tracked_targets!r}"
    )
    if previous.get("target_type") == "youtube":
        debug_log(
            "YouTube選択理由: operation_historyの逆順検索で最初に該当した"
            "opened/closedイベント。メモ帳が選ばれなかった場合、"
            "有効なactive_targetまたはそれより新しい対象イベントがありません。"
        )
    return reopen_target(previous.get("target_type"), previous.get("target"))

# =========================================================
# コマンド処理
# =========================================================

def process_command(
    user_input,
    _compound_dispatch=False
):

    global pending_action

    if not user_input:

        return True

    text = user_input.strip()

    command = normalize_command(
        text
    )

    print(
        "認識したコマンド："
        + command
    )
    debug_log(
        "[COMMAND] process_command認識: "
        f"text={text!r}, command={command!r}, active_target={active_target!r}"
    )

    record_operation(
        "utterance",
        active_target.get("type") if active_target else None,
        active_target.get("target") if active_target else None,
        details=text
    )

    # 「試運転」で操作を実行しないモードに切り替える
    if jarvis_dryrun.handle_command(text, speak=speak):
        return True

    if handle_shutdown_confirmation(text, preserve_pending=_compound_dispatch):
        return True

    # Handle only a standalone, explicit shutdown instruction here. Compound
    # phrases continue through the existing splitter and ask for confirmation
    # when their shutdown clause is dispatched.
    if is_shutdown_request(text) and not split_compound_command(text):
        request_shutdown_confirmation(text)
        return True

    if handle_windows_state_command(text):
        return True

    # Explicit close-all intent takes precedence over an unfinished
    # single-target clarification (for example, after "何を閉じますか？").
    if is_close_all_request(text):
        close_all_user_apps()
        return True

    if handle_pending_command(text):
        return True

    if process_compound_command(text):
        return True

    if normalized(text) in ("音声テスト", "テスト音声"):
        speak("これは音声テストです。", source="diagnostic")
        return True

    if handle_timer_command(text):
        return True

    if remember_explicitly(text):

        return True

    if not is_ai_web_search_request(text) and remember_important_fact(text):

        return True


    # =====================================================
    # JARVIS終了
    # =====================================================

    if command in [
        "終了",
        "終了して",
        "終了してください",
        "jarvis終了",
        "jarvisを終了"
    ]:

        speak(
            "JARVISを終了します。"
        )

        return False


    # =====================================================
    # ChatGPTの開閉と、ChatGPTを対象にした調査
    # =====================================================

    if chatgpt_mentioned(text):
        if is_close_request(text):
            close_named_site("chatgpt")
            return True

        if is_open_request(text) or is_repeat_open_request(text):
            if open_chatgpt() and is_search_request(text):
                query = extract_search_query(text)
                if query:
                    speak("ChatGPTを使って調べます。")
                    speak(ask_ai(query, search_web=True), source="conversation")
            return True

        if is_search_request(text):
            if not active_target or active_target.get("type") != "chatgpt":
                open_chatgpt()
            query = extract_search_query(text)
            if query:
                speak("ChatGPTを使って調べます。")
                speak(ask_ai(query, search_web=True), source="conversation")
            return True

    # 先行するWebサイトを会話中の「そこで」「それで」で参照する。
    if handle_search_in_active_target(text):
        return True

    if is_repeat_open_request(text):
        reopen_last_opened()
        return True


    # =====================================================
    # 時刻
    # =====================================================

    if (
        "何時" in command
        or "時間" in command
    ):

        speak(
            get_time()
        )

        return True


    # =====================================================
    # 日付
    # =====================================================

    if (
        "何日" in command
        or "今日の日付" in command
        or "今日は何日" in command
        or "曜日" in command
    ):

        speak(
            get_date()
        )

        return True


    # =====================================================
    # PC状態
    # =====================================================

    if (
        "pcの状態" in command
        or "パソコンの状態" in command
        or "cpu" in command
        or "メモリ使用率" in command
        or "バッテリー" in command
    ):

        speak(
            get_pc_status()
        )

        return True


    # =====================================================
    # 音量アップ
    # =====================================================

    volume_match = re.search(
        r"音量(?:を)?(\d{1,3})(?:パーセント|%)?に(?:して|設定して|設定|変えて|する)",
        normalized(text)
    )
    if volume_match:
        set_volume(int(volume_match.group(1)))
        return True

    if (
        "音量を上げて" in text
        or "音量上げて" in text
        or "音を大きくして" in text
        or "音大きくして" in text
    ):

        volume_up()

        return True


    # =====================================================
    # 音量ダウン
    # =====================================================

    if (
        "音量を下げて" in text
        or "音量下げて" in text
        or "音を小さくして" in text
        or "音小さくして" in text
    ):

        volume_down()

        return True


    # =====================================================
    # ミュート
    # =====================================================

    if (
        "ミュート解除" in command
        or "ミュートを解除" in command
        or "消音解除" in command
        or "消音を解除" in command
    ):

        unmute_volume()

        return True

    if (
        "ミュート" in command
        or "消音" in command
    ):

        mute_volume()

        return True


    # =====================================================
    # 設定を閉じる
    # =====================================================

    if (
        "設定" in command
        and
        (
            "閉じて" in command
            or "閉めて" in command
            or "終了して" in command
            or "終了" in command
        )
    ):

        close_settings()

        return True


    # =====================================================
    # 設定を開く
    # =====================================================

    if (
        (
            "設定" in command
            or "セッティング" in command
        )
        and
        (
            "開いて" in command
            or "開けて" in command
            or "開く" in command
            or "起動して" in command
            or "起動" in command
        )
    ):

        open_settings()

        return True


    # =====================================================
    # メモ帳を閉じる
    # =====================================================

    if (
        "メモ帳" in command
        and
        (
            "閉じて" in command
            or "閉めて" in command
        )
    ):

        close_notepad()

        return True


    # =====================================================
    # メモ帳を開く
    # =====================================================

    if (
        "メモ帳" in command
        and
        (
            "開いて" in command
            or "開けて" in command
            or "開く" in command
            or "起動" in command
        )
    ):

        open_notepad()

        return True


    # =====================================================
    # 電卓を閉じる
    # =====================================================

    if (
        "電卓" in command
        and
        (
            "閉じて" in command
            or "閉めて" in command
        )
    ):

        close_calculator()

        return True


    # =====================================================
    # 電卓を開く
    # =====================================================

    if (
        "電卓" in command
        and
        (
            "開いて" in command
            or "開けて" in command
            or "開く" in command
            or "起動" in command
        )
    ):

        open_calculator()

        return True


    # =====================================================
    # Chromeを閉じる
    # =====================================================

    if (
        (
            "chrome" in command
            or "クローム" in command
        )
        and
        (
            "閉じて" in command
            or "閉めて" in command
            or "終了して" in command
        )
    ):

        close_chrome()

        return True


    # =====================================================
    # Chromeを開く
    # =====================================================

    if (
        (
            "chrome" in command
            or "クローム" in command
        )
        and
        (
            "開いて" in command
            or "開けて" in command
            or "開く" in command
            or "起動して" in command
            or "起動" in command
        )
    ):

        open_chrome()

        return True


    # =====================================================
    # Googleを開く
    # =====================================================

    if "google" in command or "グーグル" in command or "ぐーぐる" in command:
        debug_log(f"[COMMAND] Google branch reached: command={command!r}, open={is_open_request(text)}, close={is_close_request(text)}")
        if is_close_request(text):
            close_named_site("google")
            return True
        if is_open_request(text):
            debug_log("[COMMAND] calling Google open handler")
            if is_search_request(text) and extract_search_query(text):
                google_search(extract_search_query(text))
            else:
                open_google()
            debug_log("[COMMAND] returned from Google open handler")
            return True


    # =====================================================
    # YouTubeを開く
    # =====================================================

    if any(name in command for name in ("youtube", "ユーチューブ", "ゆーちゅーぶ")):
        debug_log(f"[COMMAND] YouTube branch reached: command={command!r}, open={is_open_request(text)}, close={is_close_request(text)}")
        if is_close_request(text):
            close_named_site("youtube")
            return True
        if is_open_request(text):
            debug_log("[COMMAND] calling YouTube open handler")
            if is_search_request(text) and extract_search_query(text):
                youtube_search(extract_search_query(text))
            else:
                open_youtube()
            debug_log("[COMMAND] returned from YouTube open handler")
            return True


    # =====================================================
    # デスクトップ
    # =====================================================

    if (
        "デスクトップ" in command
        and
        (
            "開いて" in command
            or "開けて" in command
            or "開く" in command
        )
    ):

        open_folder(
            get_desktop_path(),
            "デスクトップ"
        )

        return True


    # =====================================================
    # ダウンロード
    # =====================================================

    if (
        "ダウンロード" in command
        and
        (
            "開いて" in command
            or "開けて" in command
            or "開く" in command
        )
    ):

        open_folder(
            get_downloads_path(),
            "ダウンロード"
        )

        return True


    # =====================================================
    # ドキュメント
    # =====================================================

    if (
        "ドキュメント" in command
        and
        (
            "開いて" in command
            or "開けて" in command
            or "開く" in command
        )
    ):

        open_folder(
            get_documents_path(),
            "ドキュメント"
        )

        return True


    # =====================================================
    # 対象名を聞き返してから開く
    # =====================================================

    if command in ("開いて", "開いてください", "開けて", "開けてください"):

        pending_action = "open"
        speak("何を開きますか？")
        return True


    # =====================================================
    # 「閉じて」
    # =====================================================

    if command in ("閉じて", "閉じてください", "閉じてくれ", "閉めて", "閉めてください"):

        pending_action = "close"
        speak("何を閉じますか？")
        return True

    if command in [
        "それを閉じて",
        "これを閉じて",
        "それ閉じて",
        "これ閉じて",
        "さっきの閉じて",
        "さっきのを閉じて",
        "さっきのやつ閉じて",
        "今開いているもの閉じて",
        "今のを閉じて",
        "最後に開いたもの閉じて",
        "それ終了して",
        "これ終了して"
    ] or (is_close_request(text) and any(word in command for word in ("それ", "これ", "さっき", "今の", "最後に開いた", "そこ"))):

        close_last_opened()

        return True


    # =====================================================
    # YouTube検索
    # =====================================================

    youtube_patterns = [
        "youtubeで",
        "youtubeを検索して",
        "ユーチューブで",
        "ユーチューブを検索して",
        "ゆーちゅーぶで"
    ]

    for pattern in youtube_patterns:

        normalized_pattern = (
            normalize_command(pattern)
        )

        if normalized_pattern in command:

            keyword = extract_search_query(text)

            if keyword:

                youtube_search(
                    keyword
                )

            else:

                speak(
                    "YouTubeで何を検索しますか？"
                )

            return True


    # Keep explicit Google-search requests on their existing browser route.
    google_search_patterns = (
        "googleで", "googleを検索", "グーグルで", "グーグルを検索",
        "ぐーぐるで", "ぐーぐるを検索"
    )
    if any(pattern in command for pattern in google_search_patterns) and is_search_request(text):
        keyword = extract_search_query(text)
        if keyword:
            google_search(keyword)
        else:
            speak("Googleで何を検索しますか？")
        return True

    # General research/search requests use Responses API web_search and do not
    # open a Google results page.
    if handle_ai_web_search(text):
        return True


    # =====================================================
    # Google検索
    # =====================================================

    search_words = [
        "検索して",
        "検索する",
        "調べて",
        "調べる",
        "探して",
        "探す"
    ]

    for word in search_words:

        if word in command:

            keyword = extract_search_query(text)

            if keyword:

                google_search(
                    keyword
                )

            else:

                speak(
                    "何を検索しますか？"
                )

            return True


    # =====================================================
    # 画面を見る（視覚）
    # =====================================================
    if handle_vision_command(text, speak=speak):
        return True


    # =====================================================
    # AI
    # =====================================================

    print("AIに質問しています...")

    # 合言葉で拾えなかった発話は、AIが道具を選んで実行する
    try:
        answer, used_tools = jarvis_tools.ask_with_tools(
            text,
            namespace=globals(),
            history=conversation_history
        )
    except Exception as e:
        debug_log(f"[TOOLS] failed: {e!r}")
        answer, used_tools = ask_ai(text), []

    if not answer:
        answer = ask_ai(text)

    if used_tools:
        conversation_history.append({"role": "user", "content": text})
        conversation_history.append({"role": "assistant", "content": answer})
        conversation_history[:] = conversation_history[-MAX_HISTORY_MESSAGES:]
        save_json(HISTORY_FILE, conversation_history)

    speak(answer, source="conversation")

    return True


# =========================================================
# Windows起動時の自動起動
# =========================================================

def register_startup():

    try:

        python_exe = sys.executable

        if python_exe.lower().endswith(
            "python.exe"
        ):

            python_exe = (
                python_exe[:-10]
                + "pythonw.exe"
            )

        script_path = os.path.abspath(
            __file__
        )

        command = (
            f'"{python_exe}" '
            f'"{script_path}"'
        )

        key_path = (
            r"Software\Microsoft\Windows"
            r"\CurrentVersion\Run"
        )

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            key_path,
            0,
            winreg.KEY_SET_VALUE
        ) as key:

            winreg.SetValueEx(
                key,
                "JARVIS",
                0,
                winreg.REG_SZ,
                command
            )

        print(
            "Windows起動時のJARVIS自動起動を"
            "登録しました。"
        )

        return True

    except Exception as e:

        print(
            "自動起動登録エラー:",
            e
        )

        return False


def remove_startup():

    try:
        key_path = (
            r"Software\Microsoft\Windows"
            r"\CurrentVersion\Run"
        )
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            key_path,
            0,
            winreg.KEY_SET_VALUE
        ) as key:
            winreg.DeleteValue(key, "JARVIS")
        print("Windows起動時の自動起動を解除しました。")
        return True
    except FileNotFoundError:
        print("自動起動の登録はありません。")
        return True
    except Exception as e:
        print("自動起動解除エラー:", e)
        return False


# =========================================================
# メイン
# =========================================================

def main():

    parser = argparse.ArgumentParser(description="Windows向けJARVIS")
    parser.add_argument("--install-startup", action="store_true", help="Windows起動時の自動起動を登録")
    parser.add_argument("--remove-startup", action="store_true", help="Windows起動時の自動起動を解除")
    args = parser.parse_args()

    if args.remove_startup:
        remove_startup()
        return

    if args.install_startup:
        register_startup()
        return

    print()
    print(
        "========================================"
    )
    print(
        "             JARVIS 起動"
    )
    print(
        "========================================"
    )
    print()

    # 試運転モードの準備（環境変数 JARVIS_DRY_RUN=1 なら起動時からON）
    jarvis_dryrun.install(globals())

    print("待機中は『ジャービス』で会話を開始します。")
    print("会話中はウェイクワード不要です。『おやすみ』で待機に戻ります。")

    print()

    # -----------------------------------------
    # マイク準備
    # -----------------------------------------

    try:

        with sr.Microphone() as source:

            print(
                "周囲の音を調整しています..."
            )

            recognizer.adjust_for_ambient_noise(
                source,
                duration=1
            )

        print(
            "準備完了。"
        )

    except Exception as e:

        print(
            "マイク初期化エラー:",
            e
        )

        speak(
            "マイクを使用できません。"
        )

        return


    # -----------------------------------------
    # キーボード入力も使えるよう、入力待ちを別スレッドで行う。
    if sys.stdin is not None and sys.stdin.isatty():
        threading.Thread(target=keyboard_listener, daemon=True).start()

    WINDOW_STATE_STOP.clear()
    threading.Thread(target=observe_foreground_windows, daemon=True).start()

    active_conversation = False
    speak("待機しています。ジャービスと言うか、入力してください。", source="startup")

    # ウェイクワード待機と連続会話を分ける。
    # -----------------------------------------

    while True:

        try:

            command = get_next_input()

            if handle_timer_notification(command):
                continue

            # 何も聞き取れなかった場合
            if not command:

                continue

            if not active_conversation:
                folded = normalized(command)
                if not any(normalized(word) in folded for word in WAKE_WORDS):
                    continue

                active_conversation = True
                command = remove_wake_word(command)
                speak("はい、どうぞ。")

                # 「ジャービス」だけで呼びかけた場合は次の発話を待つ。
                if not command:
                    continue

            folded = normalized(command)
            if any(normalized(word) in folded for word in SLEEP_WORDS):
                active_conversation = False
                speak("待機します。また呼んでください。")
                continue

            # 会話中に呼びかけ語を付けても、そのまま命令として処理する。
            command = remove_wake_word(command) or command
            result = process_command(command)

            if result is False:

                break

        except KeyboardInterrupt:

            print()

            print(
                "JARVISを終了します。"
            )

            break

        except Exception as e:

            print(
                "メインループエラー:",
                e
            )

            time.sleep(1)


    WINDOW_STATE_STOP.set()


# =========================================================
# 起動
# =========================================================

if __name__ == "__main__":

    main()
