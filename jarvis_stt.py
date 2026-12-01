"""JARVIS 音声認識の強化アドオン。

Googleの無料認識（speech_recognition の recognize_google）は日本語が弱いので、
OpenAIの文字起こしに切り替えられるようにする。既定は「Googleで試して、失敗したらOpenAI」。

main.py への変更（2か所）:
 1) import に追加
      import jarvis_stt
 2) listen() の認識部分を差し替え
      text = jarvis_stt.recognize(audio, recognizer, client=client, language="ja-JP")

環境変数:
  JARVIS_STT=auto     既定。Googleで試し、聞き取れなければOpenAIで再挑戦
  JARVIS_STT=openai   最初からOpenAIで認識（精度は上がるが1回1〜2秒かかる）
  JARVIS_STT=google   今までどおりGoogleだけ
  JARVIS_STT_MODEL    OpenAIのモデル名（既定 gpt-4o-transcribe）

確認方法:
  python jarvis_stt.py            マイクで5秒録って、両方の結果と所要時間を表示
  python jarvis_stt.py --device   マイクの一覧を表示
"""

import argparse
import os
import tempfile
import time

PRIMARY = os.getenv("JARVIS_STT", "auto").lower()
MODEL = os.getenv("JARVIS_STT_MODEL", "gpt-4o-transcribe")
LANGUAGE_HINT = os.getenv("JARVIS_STT_PROMPT", "ジャービス、試運転、音量、画面、メモ帳")


def _openai_client():
    from openai import OpenAI
    return OpenAI()


def transcribe_openai(audio, client=None, model=MODEL):
    """OpenAIの文字起こしで認識する。失敗したら例外を投げる。"""
    if client is None:
        client = _openai_client()

    wav_bytes = audio.get_wav_data(convert_rate=16000, convert_width=2)
    handle = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    path = handle.name
    try:
        handle.write(wav_bytes)
        handle.close()
        with open(path, "rb") as wav_file:
            kwargs = {
                "model": model,
                "file": wav_file,
                "language": "ja",
            }
            try:
                response = client.audio.transcriptions.create(
                    prompt=LANGUAGE_HINT, **kwargs
                )
            except TypeError:
                # prompt を受け付けないモデル向け
                wav_file.seek(0)
                response = client.audio.transcriptions.create(**kwargs)
        return str(getattr(response, "text", "") or "").strip()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def recognize(audio, recognizer, client=None, language="ja-JP"):
    """音声を文字にする。認識できなければ空文字を返す。"""
    google_error = None

    if PRIMARY != "openai":
        try:
            text = recognizer.recognize_google(audio, language=language).strip()
            # 短すぎる結果は聞き漏らしのことが多いので、OpenAIで取り直す
            if len(text) >= 3:
                return text
        except Exception as error:
            google_error = error

    if PRIMARY == "google":
        return ""

    try:
        return transcribe_openai(audio, client=client)
    except Exception as error:
        print("OpenAI音声認識エラー:", error)
        if google_error is not None:
            print("Google音声認識も失敗:", google_error)
        return ""


def _list_microphones():
    import speech_recognition as sr

    print("マイク一覧:")
    for index, name in enumerate(sr.Microphone.list_microphone_names()):
        print(f"  {index}: {name}")


def _try(seconds=5):
    import speech_recognition as sr

    recognizer = sr.Recognizer()
    print(f"{seconds}秒録音します。話しかけてください...")
    with sr.Microphone() as source:
        recognizer.adjust_for_ambient_noise(source, duration=1)
        audio = recognizer.listen(source, timeout=8, phrase_time_limit=seconds)

    print("録音しました。")
    try:
        started = time.time()
        google = recognizer.recognize_google(audio, language="ja-JP")
        print(f"Google : {google}  ({time.time() - started:.1f}秒)")
    except Exception as error:
        print(f"Google : 失敗 ({type(error).__name__})")

    try:
        started = time.time()
        openai_text = transcribe_openai(audio)
        print(f"OpenAI : {openai_text}  ({time.time() - started:.1f}秒)")
    except Exception as error:
        print(f"OpenAI : 失敗 ({error})")

    print("\nJARVIS_STT=openai で起動すると OpenAI の結果を使います。")
    print("auto なら Google を試して、失敗したときだけ OpenAI に切り替えます。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="JARVIS 音声認識の確認")
    parser.add_argument("--device", action="store_true", help="マイクの一覧")
    parser.add_argument("--seconds", type=int, default=5, help="録音する秒数")
    args = parser.parse_args()

    if args.device:
        _list_microphones()
    else:
        _try(args.seconds)
