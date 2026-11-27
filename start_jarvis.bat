@echo off
chcp 65001 >nul
cd /d "%~dp0"

REM ============================================
REM  JARVIS 起動用バッチ
REM  main.py と同じフォルダに置いてダブルクリック
REM ============================================

REM --- 使うPythonを決める（.venv があればそちらを使う） ---
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

REM --- APIキーが無ければ起動できないので案内して止める ---
if "%OPENAI_API_KEY%"=="" (
  echo.
  echo   OPENAI_API_KEY が設定されていません。
  echo   次のどちらかで設定してください。
  echo     1^) 環境変数に OPENAI_API_KEY を登録してから起動
  echo     2^) このファイルの下の行の先頭 REM を消してキーを書く
  echo.
  echo   REM set "OPENAI_API_KEY=sk-..."
  echo.
  pause
  exit /b 1
)

echo JARVIS を起動します...
"%PY%" main.py

if errorlevel 1 (
  echo.
  echo   エラーで終了しました。上のメッセージを確認してください。
  echo   よくある原因: 必要なライブラリの不足 / マイクが使えない / APIキーが無効
  pause
)
