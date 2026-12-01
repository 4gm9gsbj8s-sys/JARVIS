"""JARVIS 試運転モード。

ONの間は、PCを操作する関数を「実行せず、何をしようとしたかだけ言う」ものに差し替える。
聞き違いでアプリを閉じてしまう事故を防ぐための確認用。

main.py への変更（3か所）:
 1) import に追加
      import jarvis_dryrun
 2) main() の先頭（引数の処理が終わったあと）で、操作関数を差し替える
      jarvis_dryrun.install(globals())
 3) process_command() の早い段階（record_operation のあと）で、声で切替できるようにする
      if jarvis_dryrun.handle_command(text, speak=speak):
          return True

使い方:
  「試運転」または「試運転モード」で ON
  「試運転やめて」で OFF
  起動時からONにするには環境変数 JARVIS_DRY_RUN=1
"""

import os

DRY_RUN_ENV = os.getenv("JARVIS_DRY_RUN", "0") == "1"

ON_WORDS = ("試運転", "ドライラン", "お試しモード", "実行しないモード")
# 「試運転」＋これらが入っていればOFF扱い（辞めて/止めて/終わって などの揺れを吸収）
OFF_HINTS = ("やめ", "辞め", "止め", "終わ", "オフ", "解除", "抜け", "off")

# 実行を止める操作。読み取り系（時刻・PC状態・一覧）はそのまま動かす。
ACTIONS = {
    "open_chrome": "Chromeを開く",
    "close_chrome": "Chromeを閉じる",
    "open_notepad": "メモ帳を開く",
    "close_notepad": "メモ帳を閉じる",
    "open_calculator": "電卓を開く",
    "close_calculator": "電卓を閉じる",
    "open_settings": "設定を開く",
    "close_settings": "設定を閉じる",
    "open_google": "Googleを開く",
    "open_youtube": "YouTubeを開く",
    "open_chatgpt": "ChatGPTを開く",
    "close_named_site": "サイトを閉じる",
    "open_tracked_site": "サイトを開く",
    "close_last_opened": "直前に開いたものを閉じる",
    "open_folder": "フォルダを開く",
    "close_all_user_apps": "アプリをまとめて閉じる",
    "set_volume": "音量を設定する",
    "volume_up": "音量を上げる",
    "volume_down": "音量を下げる",
    "mute_volume": "消音にする",
    "unmute_volume": "消音を解除する",
    "request_shutdown_confirmation": "シャットダウンする",
}

_enabled = DRY_RUN_ENV
_namespace = None
_originals = {}


def is_enabled():
    return _enabled


def _stub(label, original_name):
    def stub(*args, **kwargs):
        print(f"[試運転] {label} は実行しません（{original_name}）")
        speaker = (_namespace or {}).get("speak")
        if speaker is not None:
            try:
                speaker(f"試運転です。{label}の操作でした。")
            except Exception:
                pass
        return True

    return stub


def install(namespace):
    """main.py の操作関数を差し替える（OFFなら何もしない）。"""
    global _namespace
    _namespace = namespace
    _originals.clear()
    for name in ACTIONS:
        function = namespace.get(name)
        if callable(function):
            _originals[name] = function

    if _enabled:
        _apply(True)
    return len(_originals)


def _apply(flag):
    global _enabled
    _enabled = flag
    for name, original in _originals.items():
        _namespace[name] = _stub(ACTIONS[name], name) if flag else original


def set_enabled(flag):
    if flag == _enabled:
        return False
    if _namespace is None:
        return False
    _apply(flag)
    return True


def handle_command(text, speak=None):
    """「試運転」で切替。処理したら True。"""
    command = "".join(str(text or "").split())
    if not command:
        return False

    say = speak or (lambda message, **kwargs: print("JARVIS：" + message))

    lowered = command.lower()
    mode_word = any(word in command for word in ON_WORDS)
    off_hint = any(word in lowered for word in OFF_HINTS)

    if mode_word and off_hint:
        if set_enabled(False):
            say("試運転を終わりにしました。操作が実行されるようになります。")
        else:
            say("試運転は入っていません。")
        return True

    if mode_word:
        if set_enabled(True):
            say("試運転モードにしました。操作は実行せず、何をしようとしたかだけ伝えます。")
        else:
            say("すでに試運転モードです。")
        return True

    return False


def report_tool(name, arguments):
    """道具呼び出し用: 実行せずに内容だけ返す。"""
    print(f"[試運転] 道具 {name} は実行しません（引数: {arguments}）")
    return f"試運転モードのため実行していません（{name} / {arguments}）"
