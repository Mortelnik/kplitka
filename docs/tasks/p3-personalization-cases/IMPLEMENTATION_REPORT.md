> Актуализация 11.12.2026: реализация опубликована в 57e37ef26d621e32e486671768e43f3e024258ab; ручной harness — 604 passed, lint/package/tests exit 0. Прежние сбои ниже сохранены. Реальные P2/P4 и доставка клиенту остаются непроверенными.

# Отчёт разработчика: P3 персонализация и кейсы

Статус: реализация подготовлена; файловые проверки заблокированы правами sandbox, необходим ручной прогон. Не является приёмкой владельца.

## Контекст

- Контракт: `docs/tasks/p3-personalization-cases/TASK.md`.
- Рабочая папка: `C:/Users/roman/.kalitka/kplitka-p3-f1-f2`; ветка `codex/p3-f1-f2-evidence`.
- Базовый и текущий HEAD: `ae6cbc540d79116b38f933f22b5fc8c0433020e0`.

## Изменения

| Файл | Изменение |
|---|---|
| `src/kp_plugin/docgen/protocol_v2.py` | Текст на основе подтверждённой задачи и выбранных имени, сезона и количества. Детерминированный отбор кейсов по полной задаче, правам и источникам; повторная проверка перед публикацией. DOCX содержит текст и источники выбранных кейсов. Расчёт не изменяется. |
| `tests/test_p3_personalization_cases.py` | Новые тесты подтверждённых и неизвестных фактов, отбора и запрета, пустых и недопустимых кейсов, детерминизма, сумм и публичной генерации/хешей. |
| `docs/tasks/p3-personalization-cases/TASK.md` | Контракт и границы. |
| `docs/tasks/p3-personalization-cases/IMPLEMENTATION_REPORT.md` | Настоящий отчёт. |

Новых зависимостей, изменений схемы, gate, P1/P2/P4/P5, профилей и существующих тестов нет.

## Проверки

- `uv run python scripts/check.py`: не запущена, `uv` отсутствует в PATH; установки не выполнялись.
- Полный `scripts/check.py` через существующий `C:/Users/roman/.kalitka/kplitka/.venv/Scripts/python.exe`, `PYTHONPATH=src`, `PYTEST_ADDOPTS=--ignore=out`: **exit 1**, lint PASS (0), package PASS (0), pytest exit 1: **464 passed, 140 errors** из-за доступа к временным каталогам. Отчёт: `out/checks/20261210T213927155427Z-04d8dc13/report.json`. Исключён `out` из сбора диагностических каталогов, не из тестов проекта.
- Целевой `pytest tests/test_p3_personalization_cases.py -q --basetemp=out/p3-personalization-pytest`: exit 1; три логических теста прошли, два теста файловых сценариев заблокированы `PermissionError` доступа к basetemp; pytest также получил ошибку при завершении.
- Повторены доступные логические тесты после последней правки: **3 passed, 2 deselected**, exit 0. Ruff изменённых Python-файлов и `git diff --check`: exit 0.

## Ограничения

Схема Case не содержит связей с продуктом, категорией или признаками. Релевантность устанавливается лишь при полном совпадении текста problem с подтверждённой задачей после нормализации регистра и пробелов; семантический подбор и вывод о связи кейса с товаром не выполняются. `use_permission=unknown` исключается, `prohibited` не предусмотрен схемой и отвергается валидатором. Синтетический профиль не является одобренным P4.

Публичная генерация с кейсом и без него, SHA-256 и сравнение содержимого DOCX в текущей среде не проверены: потребуются тесты ниже. Реальный P2/P4, доставка клиенту, визуальная проверка и коммерческая пригодность не подтверждены.

## Ручная проверка PowerShell

В терминале, имеющем доступ к создаваемым временным каталогам:

```powershell
Set-Location 'C:\Users\roman\.kalitka\kplitka-p3-f1-f2'
$python = 'C:\Users\roman\.kalitka\kplitka\.venv\Scripts\python.exe'
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$tempRoot = Join-Path (Get-Location) 'out\manual-p3-temp'
New-Item -ItemType Directory -Force -Path $tempRoot | Out-Null
$env:TEMP = $tempRoot
$env:TMP = $tempRoot
$base = Join-Path (Get-Location) ('out\manual-p3-pytest-' + [guid]::NewGuid().ToString('N'))
& $python -m pytest tests/test_p3_personalization_cases.py tests/test_production_v2.py tests/test_protocol_v2.py -q --basetemp=$base
$LASTEXITCODE
$env:PYTEST_ADDOPTS = '--ignore=out'
& $python scripts/check.py
$LASTEXITCODE
git diff --check
```

Зафиксировать коды и новый путь `report.json`; не использовать результаты предыдущего commit как доказательство этих изменений.
