"""JARVIS ツール呼び出しアドオン。

合言葉で拾えなかった発話をAIに渡し、AIが「使える道具」から自分で選んで実行する。
既存のキーワード処理はそのまま残るので、動いているものが壊れない。

main.py への変更（2か所）:
 1) import に追加
      import jarvis_tools
 2) 最後のAIフォールバックを差し替え
      print("AIに質問しています...")
      try:
          answer, used_tools = jarvis_tools.ask_with_tools(
              text, namespace=globals(), history=conversation_history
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

確認方法:
  python jarvis_tools.py --list            使える道具の一覧と引数
  python jarvis_tools.py --check           通信なしの自己テスト（雛形・実行経路の検証）
  python jarvis_tools.py --ask "音量を30にして"   APIに聞いて、選ばれた道具と結果を表示（実行もする）
"""

import argparse
import contextlib
import json
import os
import sys

import jarvis_dryrun

# 画像・文章と同じモデルを使ってよい。道具に対応したモデル名に変える場合はここ。
MODEL = os.getenv("JARVIS_TOOL_MODEL", "gpt-5.6-luna")
MAX_ROUNDS = 3

INSTRUCTIONS = (
    "あなたは日本語で話すWindowsアシスタントJARVISです。"
    "道具（function）が使えるときは迷わず使い、結果に基づいて短く答えてください。"
    "道具を実行した場合は、実行した内容を1文で伝え、長い説明や箇条書きはしないでください。"
    "道具の結果に書かれていない数値や事実を作らないでください。"
    "道具でできないことを、できたと言わないでください。"
)

_APP_TARGETS = [
    "chrome", "notepad", "calculator", "settings",
    "desktop", "downloads", "documents",
    "google", "youtube", "chatgpt",
]

TOOLS = [
    {
        "name": "get_pc_status",
        "description": "PCのCPU使用率・メモリ使用率・バッテリー残量を調べる。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "set_volume",
        "description": "音量を指定したパーセントに設定する。",
        "parameters": {
            "type": "object",
            "properties": {
                "percent": {"type": "integer", "minimum": 0, "maximum": 100,
                            "description": "0〜100の音量"},
            },
            "required": ["percent"],
        },
    },
    {
        "name": "change_volume",
        "description": "音量を少し上げる、または下げる。",
        "parameters": {
            "type": "object",
            "properties": {
                "direction": {"type": "string", "enum": ["up", "down"]},
            },
            "required": ["direction"],
        },
    },
    {
        "name": "set_mute",
        "description": "消音にする、または消音を解除する。",
        "parameters": {
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": ["mute", "unmute"]},
            },
            "required": ["state"],
        },
    },
    {
        "name": "open_target",
        "description": "アプリ・フォルダ・サイトを開く。",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": _APP_TARGETS},
            },
            "required": ["target"],
        },
    },
    {
        "name": "close_target",
        "description": "開いているアプリ・サイトを閉じる。",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string",
                           "enum": _APP_TARGETS + ["last"]},
            },
            "required": ["target"],
        },
    },
    {
        "name": "list_windows",
        "description": "今開いているアプリの一覧を取得する。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "read_screen",
        "description": "画面を撮って、表示内容について答える。",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string",
                             "description": "画面について聞きたいこと"},
            },
            "required": ["question"],
        },
    },
    {
        "name": "search_web",
        "description": "最新情報や調べものをWeb検索して要約する。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "検索したい内容"},
            },
            "required": ["query"],
        },
    },
]

TOOL_SPECS = [
    {"type": "function", "name": tool["name"],
     "description": tool["description"], "parameters": tool["parameters"]}
    for tool in TOOLS
]


class ToolError(RuntimeError):
    pass


def _fn(namespace, name):
    function = namespace.get(name)
    if function is None:
        raise ToolError(f"{name} が見つかりません")
    return function


@contextlib.contextmanager
def _silenced(namespace):
    """道具の実行中は読み上げを止める（二重に喋らないように）。"""
    original = namespace.get("speak")
    namespace["speak"] = lambda *args, **kwargs: None
    try:
        yield
    finally:
        if original is not None:
            namespace["speak"] = original


def _open_target(namespace, target):
    if target == "chrome":
        return _fn(namespace, "open_chrome")()
    if target == "notepad":
        return _fn(namespace, "open_notepad")()
    if target == "calculator":
        return _fn(namespace, "open_calculator")()
    if target == "settings":
        return _fn(namespace, "open_settings")()
    if target == "desktop":
        return _fn(namespace, "open_folder")(_fn(namespace, "get_desktop_path")(), "デスクトップ")
    if target == "downloads":
        return _fn(namespace, "open_folder")(_fn(namespace, "get_downloads_path")(), "ダウンロード")
    if target == "documents":
        return _fn(namespace, "open_folder")(_fn(namespace, "get_documents_path")(), "ドキュメント")
    if target == "google":
        return _fn(namespace, "open_google")()
    if target == "youtube":
        return _fn(namespace, "open_youtube")()
    if target == "chatgpt":
        return _fn(namespace, "open_chatgpt")()
    raise ToolError(f"開けない対象です: {target}")


def _close_target(namespace, target):
    if target == "chrome":
        return _fn(namespace, "close_chrome")()
    if target == "notepad":
        return _fn(namespace, "close_notepad")()
    if target == "calculator":
        return _fn(namespace, "close_calculator")()
    if target == "settings":
        return _fn(namespace, "close_settings")()
    if target in ("chatgpt", "google", "youtube"):
        return _fn(namespace, "close_named_site")(target)
    if target == "last":
        return _fn(namespace, "close_last_opened")()
    raise ToolError(f"閉じられない対象です: {target}")


def execute(namespace, name, arguments):
    """道具を1つ実行して、結果を文字列で返す（試運転中は実行しない）。"""
    arguments = arguments or {}
    if jarvis_dryrun.is_enabled():
        return jarvis_dryrun.report_tool(name, arguments)
    with _silenced(namespace):
        try:
            if name == "get_pc_status":
                return str(_fn(namespace, "get_pc_status")())

            if name == "set_volume":
                percent = int(arguments["percent"])
                ok = _fn(namespace, "set_volume")(max(0, min(100, percent)))
                return f"音量を{percent}パーセントにしました" if ok else "音量を変更できませんでした"

            if name == "change_volume":
                direction = arguments["direction"]
                if direction == "up":
                    _fn(namespace, "volume_up")()
                    return "音量を上げました"
                _fn(namespace, "volume_down")()
                return "音量を下げました"

            if name == "set_mute":
                if arguments["state"] == "mute":
                    _fn(namespace, "mute_volume")()
                    return "消音にしました"
                _fn(namespace, "unmute_volume")()
                return "消音を解除しました"

            if name == "open_target":
                _open_target(namespace, arguments["target"])
                return f"{arguments['target']} を開きました"

            if name == "close_target":
                _close_target(namespace, arguments["target"])
                return f"{arguments['target']} を閉じました"

            if name == "list_windows":
                windows = _fn(namespace, "get_closeable_app_windows")(include_explorer=True) or []
                names = []
                for window in windows:
                    label = _fn(namespace, "window_app_name")(window)
                    if label not in names:
                        names.append(label)
                return "開いているアプリ: " + ("、".join(names) if names else "なし")

            if name == "read_screen":
                import jarvis_vision
                return jarvis_vision.ask_about_screen(arguments.get("question", ""))

            if name == "search_web":
                return str(_fn(namespace, "ask_ai")(arguments["query"], search_web=True))

            raise ToolError(f"知らない道具です: {name}")
        except ToolError:
            raise
        except Exception as error:
            return f"実行できませんでした（{type(error).__name__}）"


def ask_with_tools(user_input, namespace, history=None):
    """発話をAIに渡し、必要なら道具を実行して、最終的な返答を返す。

    戻り値: (answer, used_tool_names)
    """
    client = namespace.get("client")
    if client is None:
        raise ToolError("OpenAIクライアントがありません（APIキー未設定の可能性）")

    messages = list(history or [])
    messages.append({"role": "user", "content": user_input})

    used = []
    for _ in range(MAX_ROUNDS):
        instructions = INSTRUCTIONS
        if jarvis_dryrun.is_enabled():
            instructions += (
                "\nいまは試運転モードです。道具は実行されません。"
                "実際には実行していないこと、何をしようとしたかだけを短く伝えてください。"
            )

        response = client.responses.create(
            model=MODEL,
            instructions=instructions,
            input=messages,
            tools=TOOL_SPECS,
            tool_choice="auto",
            store=False,
        )

        calls = [item for item in getattr(response, "output", [])
                 if getattr(item, "type", None) == "function_call"]

        if not calls:
            return (getattr(response, "output_text", "") or "").strip(), used

        for call in calls:
            used.append(call.name)
            messages.append({
                "type": "function_call",
                "call_id": call.call_id,
                "name": call.name,
                "arguments": call.arguments,
            })
            try:
                arguments = json.loads(call.arguments or "{}")
            except json.JSONDecodeError:
                arguments = {}
            output = execute(namespace, call.name, arguments)
            messages.append({
                "type": "function_call_output",
                "call_id": call.call_id,
                "output": output,
            })

    return "", used


# ---------------------------------------------------------
# 確認用コマンド
# ---------------------------------------------------------

def _print_tools():
    for tool in TOOLS:
        params = list(tool["parameters"].get("properties", {}) or {})
        print(f"- {tool['name']}: {tool['description']}")
        if params:
            print(f"    引数: {', '.join(params)}")


def _check():
    failures = []

    names = [tool["name"] for tool in TOOLS]
    if len(names) != len(set(names)):
        failures.append("道具名が重複しています")
    for spec in TOOL_SPECS:
        if spec["type"] != "function" or not spec.get("parameters"):
            failures.append(f"雛形が不正: {spec.get('name')}")

    fake = {
        "get_pc_status": lambda: "CPU使用率は5パーセントです。",
        "set_volume": lambda percent: True,
        "volume_up": lambda: None,
        "volume_down": lambda: None,
        "mute_volume": lambda: None,
        "unmute_volume": lambda: None,
        "open_chrome": lambda: True,
        "open_notepad": lambda: True,
        "open_calculator": lambda: True,
        "open_settings": lambda: True,
        "open_google": lambda: True,
        "open_youtube": lambda: True,
        "open_chatgpt": lambda: True,
        "open_folder": lambda path, name: True,
        "get_desktop_path": lambda: "C:/Users/test/Desktop",
        "get_downloads_path": lambda: "C:/Users/test/Downloads",
        "get_documents_path": lambda: "C:/Users/test/Documents",
        "close_chrome": lambda: True,
        "close_notepad": lambda: True,
        "close_calculator": lambda: True,
        "close_settings": lambda: True,
        "close_named_site": lambda target: True,
        "close_last_opened": lambda: True,
        "get_closeable_app_windows": lambda include_explorer=False: [
            {"hwnd": 1, "pid": 1, "process_name": "chrome.exe", "title": "テスト"},
        ],
        "window_app_name": lambda window: "Chrome",
        "ask_ai": lambda query, search_web=False: "検索結果の要約",
        "speak": lambda *args, **kwargs: None,
    }

    cases = [
        ("get_pc_status", {}, "CPU"),
        ("set_volume", {"percent": 30}, "30"),
        ("change_volume", {"direction": "down"}, "下げ"),
        ("set_mute", {"state": "mute"}, "消音"),
        ("open_target", {"target": "chrome"}, "開きました"),
        ("close_target", {"target": "last"}, "閉じました"),
        ("list_windows", {}, "Chrome"),
    ]
    for name, args, expect in cases:
        result = execute(fake, name, args)
        if expect not in result:
            failures.append(f"{name} の結果が想定外: {result}")
        else:
            print(f"OK  {name} -> {result}")

    # 道具の実行中は読み上げが止まっていること
    spoken = []
    fake["speak"] = lambda *a, **k: spoken.append(a)
    execute(fake, "change_volume", {"direction": "up"})
    if spoken:
        failures.append("道具の実行中に読み上げが走っています")

    if failures:
        print("\nNG:")
        for failure in failures:
            print(" -", failure)
        return 1

    print("\n自己テスト: すべてOK（通信なし）")
    return 0


def _ask(live_input):
    # JARVIS 本体の関数を使うため main.py を読み込む（マイクは使わない）
    try:
        import main
    except Exception as error:
        print("main.py を読み込めませんでした:", error)
        print("main.py と同じフォルダで実行してください。")
        return 1

    answer, used = ask_with_tools(
        live_input, namespace=vars(main), history=getattr(main, "conversation_history", [])
    )
    print("選ばれた道具:", used or "なし")
    print("返答:", answer)


def main_cli():
    parser = argparse.ArgumentParser(description="JARVIS ツール呼び出しの確認用")
    parser.add_argument("--list", action="store_true", help="使える道具の一覧")
    parser.add_argument("--check", action="store_true", help="通信なしの自己テスト")
    parser.add_argument("--ask", metavar="発話", help="実際にAIへ聞いて道具選択を確認")
    args = parser.parse_args()

    if args.list:
        _print_tools()
        return 0
    if args.check:
        return _check()
    if args.ask:
        return _ask(args.ask) or 0

    _print_tools()
    print("\n確認: python jarvis_tools.py --check / --ask \"音量を30にして\"")
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
