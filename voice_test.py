import speech_recognition as sr

recognizer = sr.Recognizer()

with sr.Microphone() as source:
    print("🎙️ 話してください...")
    audio = recognizer.listen(source)

try:
    text = recognizer.recognize_google(audio, language="ja-JP")
    print("あなた：" + text)

except sr.UnknownValueError:
    print("うまく聞き取れませんでした。")

except sr.RequestError as e:
    print("音声認識サービスに接続できませんでした。")