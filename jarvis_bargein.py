"""JARVIS 割り込み会話アドオン。

読み上げ中もマイクを止めず、話しかけられたら読み上げを途中で止めて、
その発話をそのまま次の指示として受け取る。

main.py への変更（3か所だけ）:
 1) import に追加
      import jarvis_bargein
 2) speak() の pyttsx3 部分を差し替え（TTS本体をこのモジュールに任せる）
      with TTS_LOCK:
          jarvis_bargein.speak(speech_text, rate=TTS_RATE, volume=TTS_VOLUME)
 3) get_next_input() の先頭で、割り込みで拾った発話を優先する
      interrupted = jarvis_bargein.pop_interrupted()
      if interrupted:
          return interrupted

環境変数:
  BARGE_IN=0      割り込みを無効化（従来どおり最後まで読み上げる）
  BARGE_IN_GRACE  読み上げ開始直後に無視する秒数（既定 0.7）
  BARGE_IN_WAKE=1 「ジャービス」を含む発話だけ割り込み扱いにする（既定は何でも）
  BARGE_IN_ENERGY マイクの音量しきい値（既定 400）。自分の声を拾って止まるなら上げる。

スピーカーで鳴らすと自分の声をマイクが拾うことがある。ヘッドセットだと安定する。
"""

import os
import re
import threading
import time
import unicodedata

import speech_recognition as sr

import jarvis_stt

BARGE_IN = os.getenv("BARGE_IN", "1") != "0"
WAKE_ONLY = os.getenv("BARGE_IN_WAKE", "0") == "1"
GRACE_SECONDS = float(os.getenv("BARGE_IN_GRACE", "0.7"))
ENERGY_THRESHOLD = int(os.getenv("BARGE_IN_ENERGY", "400"))
MIN_CHARS = 3
SIMILARITY_LIMIT = 0.6
WAKE_WORDS = ("ジャービス", "じゃーびす", "jarvis")

# これだけで割り込んだときは「止めるだけ」にして、返事を返さない。
STOP_WORDS = (
    "待って", "まって", "ストップ", "止まって", "とまって", "止めて", "やめて",
    "黙って", "静かに", "キャンセル", "ちょっと",
)
MAX_STOP_CHARS = 12

_lock = threading.Lock()
_pending = []


def pop_interrupted():
    """読み上げ中に拾った発話を1つ取り出す（無ければ None）。"""
    with _lock:
        return _pending.pop(0) if _pending else None


def _clear_pending():
    with _lock:
        _pending.clear()


def _norm(text):
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = re.sub(r"[\s、。！？!?.,，．・「」『』（）()\[\]…ー-]+", "", value)
    return value.lower()


def _bigrams(value):
    if len(value) < 2:
        return {value} if value else set()
    return {value[i:i + 2] for i in range(len(value) - 1)}


def _looks_like_own_voice(heard, spoken_sentences):
    """聞こえた文が自分の読み上げ内容とほぼ同じなら True（エコー対策）。"""
    for sentence in spoken_sentences:
        if not sentence:
            continue
        if heard in sentence or sentence in heard:
            return True
        a, b = _bigrams(heard), _bigrams(sentence)
        if not a or not b:
            continue
        if len(a & b) / max(1, min(len(a), len(b))) >= SIMILARITY_LIMIT:
            return True
    return False


def _is_stop_only(heard):
    """「ちょっと待って」のような中断の合図だけなら、指示としては拾わない。"""
    if len(heard) > MAX_STOP_CHARS:
        return False
    return any(word in heard for word in STOP_WORDS)


def _listen_for_interrupt(spoken_text, stop_event, on_interrupt):
    """読み上げ中に発話を待つ。拾えたら on_interrupt() を呼んで戻る。"""
    sentences = [_norm(part) for part in re.split(r"[。！？\n]", str(spoken_text))]
    sentences = [sentence for sentence in sentences if sentence]
    if not sentences:
        return

    recognizer = sr.Recognizer()
    recognizer.energy_threshold = ENERGY_THRESHOLD
    recognizer.dynamic_energy_threshold = False

    try:
        with sr.Microphone() as source:
            while not stop_event.is_set():
                try:
                    audio = recognizer.listen(source, timeout=0.4, phrase_time_limit=5)
                except sr.WaitTimeoutError:
                    continue
                except Exception:
                    return

                try:
                    text = jarvis_stt.recognize(audio, recognizer, language="ja-JP")
                except Exception:
                    continue

                if not text:
                    continue

                text = str(text or "").strip()
                heard = _norm(text)
                if len(heard) < MIN_CHARS:
                    continue
                if _looks_like_own_voice(heard, sentences):
                    continue  # 自分の声を拾っただけ
                if WAKE_ONLY and not any(word in heard for word in WAKE_WORDS):
                    continue

                if _is_stop_only(heard):
                    on_interrupt()
                    return

                print("聞き取り（割り込み）：" + text)
                with _lock:
                    _pending.append(text)
                on_interrupt()
                return
    except Exception:
        # マイクが使えない等は割り込みなしで通常どおり読み切る
        return


def _co_initialize():
    """ワーカースレッドから SAPI を使うためのCOM初期化（Windows）。"""
    for module_name in ("comtypes", "pythoncom"):
        try:
            module = __import__(module_name)
            module.CoInitialize()
            return True
        except Exception:
            continue
    return False


def speak(text, rate=180, volume=1.0, interrupt=None):
    """読み上げる。話しかけられたら途中で止め、発話は pop_interrupted() で拾える。

    interrupt=False を渡すと、その1回は割り込まれずに読み切る（確認の読み上げなど）。
    """
    import pyttsx3

    speech_text = str(text or "")
    if not speech_text.strip():
        return

    engine_holder = {}
    done = threading.Event()

    def run_engine():
        engine = None
        _co_initialize()
        try:
            engine = pyttsx3.init("sapi5")
            engine_holder["engine"] = engine
            engine.setProperty("rate", rate)
            engine.setProperty("volume", volume)
            engine.say(speech_text)
            engine.runAndWait()
        except Exception as error:
            # 音が出ないと気づけるように必ず表示する
            print("音声出力エラー:", error)
        finally:
            done.set()
            try:
                if engine is not None:
                    engine.stop()
            except Exception:
                pass

    worker = threading.Thread(target=run_engine, daemon=True)
    worker.start()

    use_interrupt = BARGE_IN and (interrupt is not False)
    if not use_interrupt:
        done.wait()
        return

    time.sleep(GRACE_SECONDS)
    if done.is_set():
        return

    def on_interrupt():
        engine = engine_holder.get("engine")
        if engine is not None:
            try:
                engine.stop()
            except Exception:
                pass

    listener = threading.Thread(
        target=_listen_for_interrupt,
        args=(speech_text, done, on_interrupt),
        daemon=True,
    )
    listener.start()

    done.wait()
    listener.join(timeout=1.0)


if __name__ == "__main__":
    # 単体テスト: python jarvis_bargein.py "読み上げる文章"
    import sys

    speak(sys.argv[1] if len(sys.argv) > 1 else "これは割り込みのテストです。話しかけてみてください。")
    heard = pop_interrupted()
    print("割り込みで拾った発話:", heard)
