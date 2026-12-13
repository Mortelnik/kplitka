# Установка fish-kp из архива

Распакуйте архив в отдельную папку. Версия плагина и исходный commit
указаны в `release.json`. Для установки ядра нужны Python и uv.
В PowerShell из корня распакованного архива выполните:

```powershell
uv sync --locked --no-install-project
$python = (Resolve-Path .venv/Scripts/python.exe).Path
$wheel = (Get-ChildItem runtime/kp_plugin-*.whl).FullName
uv pip install --no-deps --python $python $wheel
```

Для Linux и macOS интерпретатор находится в `.venv/bin/python`.
Профили компании распространяются отдельным комплектом. Укажите путь к JSON заявки
из этого комплекта. Для автопрофиля передайте режим `--auto-xlsx`:

```powershell
& $python -I plugins/fish-kp/skills/generate-fish-kp/scripts/run_production.py --auto-xlsx --input '<company-profiles>/automobiles/request.json' --output-dir out/draft
```

В Excel на листе «Реквизиты КП» заполните название продавца, телефон,
электронную почту, ФИО и должность подписанта. Поля попадут в черновик.
Пустые поля пропускаются. Строка внизу предназначена для ручной подписи.

В Codex зарегистрируйте распакованную папку как локальный каталог плагинов
и выберите `fish-kp`. Для вызова скрипта используйте интерпретатор среды,
куда установлен wheel. Сборку и файловую выдачу в Kalitka AI проверяют
отдельно.
