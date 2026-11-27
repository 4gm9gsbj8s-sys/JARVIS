"""JARVIS 視覚アドオン（既存 main.py を壊さずに追加する用）。

main.py には次の2か所だけ足せば動きます。

1) import の並び（from openai import OpenAI の下あたり）
    from jarvis_vision import handle_vision_command

2) process_command() の「AI」フォールバックの直前
    # =====================================================
    # 画面を見る（視覚）
    # =====================================================
    if handle_vision_command(text, speak=speak):
        return True

単体テスト:
    python jarvis_vision.py            # 画面を撮って「何が映っているか」を表示
    python jarvis_vision.py "この画面のエラーを読んで"
"""

import argparse
import base64
import datetime
import os
import subprocess
import sys
from pathlib import Path

# 画像入力に対応したモデル名に変えてください（main.py と同じモデルでOK）
VISION_MODEL = "gpt-5.6-luna"

DATA_DIR = Path(os.getenv("APPDATA", str(Path.home()))) / "JARVIS"
SCREENSHOT_DIR = DATA_DIR / "vision"

# 「画面」系の名詞＋「見る・確認する」系の動詞が揃ったときだけ発動する。
SCREEN_WORDS = (
    "画面", "スクショ", "スクリーンショット",
)
LOOK_WORDS = (
    "見て", "見える", "見よう", "確認", "何が", "なにが", "何を", "なにを",
    "何か", "なにか", "説明", "教えて", "わかる", "読んで", "分析",
)


def normalized(text):
    return "".join(str(text or "").split()).lower()


def is_vision_request(text):
    """画面を見る依頼かどうか。『スクショ撮って』は既存コマンドに任せる。"""
    command = normalized(text)
    if not any(word in command for word in SCREEN_WORDS):
        return False
    # 既存コマンド（スクショ保存・画面の開閉/切替・前面アプリ確認）に任せる言い回し
    if any(word in command for word in (
        "撮って", "とって", "保存して", "閉じて", "切り替えて", "に戻って",
        "開いてる画面", "開いている画面", "起動してる", "起動している",
    )):
        return False
    return any(word in command for word in LOOK_WORDS)


def capture_screen(path=None, timeout=20):
    """全画面を撮って PNG のパスを返す。既存の save_requested_screenshot と同じ方式。"""
    if os.name != "nt":
        raise RuntimeError("画面キャプチャは Windows 専用です")

    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    if path is None:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
        path = SCREENSHOT_DIR / ("screen_" + stamp + ".png")
    path = Path(path)

    escaped_path = str(path).replace("'", "''")
    script = (
        "$ErrorActionPreference='Stop'; Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "Add-Type -TypeDefinition 'using System.Runtime.InteropServices; public static class JarvisVisionDpi { "
        "[DllImport(\"user32.dll\")] public static extern bool SetProcessDPIAware(); }'; "
        "[JarvisVisionDpi]::SetProcessDPIAware() | Out-Null; "
        "$bounds=[System.Windows.Forms.SystemInformation]::VirtualScreen; "
        "$bitmap=[System.Drawing.Bitmap]::new($bounds.Width,$bounds.Height); "
        "$graphics=[System.Drawing.Graphics]::FromImage($bitmap); try { "
        "$graphics.CopyFromScreen($bounds.Left,$bounds.Top,0,0,$bounds.Size); "
        f"$bitmap.Save('{escaped_path}',[System.Drawing.Imaging.ImageFormat]::Png) "
        "} finally { $graphics.Dispose(); $bitmap.Dispose() }"
    )
    powershell = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32", "WindowsPowerShell", "v1.0", "powershell.exe",
    )
    subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand",
         base64.b64encode(script.encode("utf-16-le")).decode("ascii")],
        check=True, timeout=timeout, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    with path.open("rb") as image:
        if image.read(8) != b"\x89PNG\r\n\x1a\n":
            raise RuntimeError("invalid screenshot file")
    return path


def ask_about_screen(question, client=None, keep_image=False):
    """スクリーンショットを撮って画像をAIに渡し、答えの文字列を返す。"""
    from openai import OpenAI

    if client is None:
        client = OpenAI()

    image_path = capture_screen()
    try:
        with image_path.open("rb") as image:
            encoded = base64.b64encode(image.read()).decode("ascii")

        instructions = (
            "あなたはWindows上で動く日本語の音声アシスタントJARVISです。"
            "渡された画像は、いまユーザーが使っているPCの画面全体です。"
            "話し言葉で短く答えてください。長い説明や箇条書きは避け、読み上げて自然な文にしてください。"
            "画面から読み取れないことは推測で断定せず、見えないと伝えてください。"
            "パスワード・認証コード・口座番号などの機密情報が画面に映っていても、"
            "その値を読み上げたり復唱したりしないでください。"
        )
        prompt = question or (
            "この画面に何が表示されているか、ユーザーが今何をしていそうかを短く説明してください。"
        )
        response = client.responses.create(
            model=VISION_MODEL,
            instructions=instructions,
            input=[{
                "role": "user",
                "content": [
                    {"type": "input_text", "text": prompt},
                    {"type": "input_image", "image_url": "data:image/png;base64," + encoded},
                ],
            }],
            store=False,
        )
        answer = (response.output_text or "").strip()
        return answer or "画面は見えましたが、説明できる内容が見つかりませんでした。"
    finally:
        if not keep_image:
            try:
                image_path.unlink()
            except OSError:
                pass


def handle_vision_command(text, speak=None, client=None):
    """main.process_command から呼ぶ入口。処理したら True を返す。"""
    if not is_vision_request(text):
        return False

    def say(message):
        if speak is not None:
            speak(message, source="vision")
        else:
            print("JARVIS：" + message)

    say("画面を確認します。")
    try:
        answer = ask_about_screen(text, client=client)
    except Exception as error:  # 通信・APIキー・キャプチャ失敗をまとめて案内する
        print("視覚エラー:", error, file=sys.stderr)
        say("画面を確認できませんでした。APIキーとネット接続を確認してください。")
        return True

    say(answer)
    return True


def main():
    parser = argparse.ArgumentParser(description="JARVIS 視覚アドオンの単体テスト")
    parser.add_argument("question", nargs="?", default="", help="画面について聞きたいこと")
    parser.add_argument("--keep", action="store_true", help="撮った画像を残す")
    args = parser.parse_args()

    image_path = capture_screen()
    print("撮影:", image_path)
    try:
        print(ask_about_screen(args.question, keep_image=True))
    finally:
        if not args.keep:
            try:
                image_path.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    main()
