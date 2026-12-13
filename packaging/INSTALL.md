# Установка fish-kp из архива

Распакуйте архив в отдельную папку. Версия плагина и исходный commit
указаны в `release.json`. Для установки ядра нужны Python и uv.
В PowerShell из корня распакованного архива выполните:

```powershell
uv sync --locked --no-install-project
$python = (Resolve-Path .venv/Scripts/python.exe).Path
$wheel = (Get-ChildItem runtime/kp_plugin-*.whl).FullName
uv pip install --no-deps --python $python $wheel
& $python -I plugins/fish-kp/skills/generate-fish-kp/scripts/run_production.py --input sample/positive-input.json --output-dir out/sample
```

Для Linux и macOS интерпретатор находится в `.venv/bin/python`.
Учебный запуск должен создать внутренний DOCX и JSON с товарной суммой
275,00 ₽. Данные в `sample/` вымышлены.

В Codex зарегистрируйте распакованную папку как локальный каталог плагинов
и выберите `fish-kp`. Для вызова скрипта используйте интерпретатор среды,
куда установлен wheel. Сборку и файловую выдачу в Kalitka AI проверяют
отдельно.
