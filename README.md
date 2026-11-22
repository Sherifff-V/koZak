# KoZak — локальный голосовой агент (Ollama)

## Установка
1. Python 3.10+
2. `pip install -r requirements.txt`
3. Скачай модели Vosk с https://alphacephei.com/vosk/models :
   - `vosk-model-small-ru-0.22` → распакуй в `models/ru`
   - `vosk-model-small-en-us-0.15` → распакуй в `models/en`
   (внутри `models/ru` должны лежать папки `am`, `conf`, `graph`…)
4. Запусти Ollama (`ollama serve`) и скачай модель, например `ollama pull qwen2.5-coder:7b`
5. `python kozak.py`

## Использование
- Скажи «КоЗак» (можно сразу с командой: «КоЗак, открой проводник») или нажми 🎙.
- Кнопка RU/EN — язык команд после слова-активатора. Само слово «КоЗак» ловится русской моделью.
- Поле внизу — текстовый промпт. Enter — отправить.
- Закрытие окна сворачивает в трей, прослушивание продолжается; при активации окно всплывает.

## Что умеет агент
open_path, open_url, launch (проводник, блокнот, браузер, любые программы), list_dir, read_file,
write_file и run_command (последние два — только после твоего подтверждения).
Рабочая папка по умолчанию: `~/KoZak` (меняется в config.json).

## Настройки — config.json (создаётся сам)
host, model, lang, workspace, wake_words, command_timeout_sec.
