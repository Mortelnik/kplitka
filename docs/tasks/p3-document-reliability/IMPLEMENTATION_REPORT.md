> Актуализация 11.12.2026: реализация опубликована в ae6cbc540d79116b38f933f22b5fc8c0433020e0; ручной harness — 599 passed, lint/package/tests exit 0. Прежние сбои ниже сохранены. Реальные P2/P4 и доставка клиенту остаются непроверенными.

# Отчёт разработчика: P3 document reliability

Статус: частично; готово к ревью, подтверждение полного прогона заблокировано правами среды.

## Контекст

- Контракт: `docs/tasks/p3-document-reliability/TASK.md`.
- Рабочая папка: `C:/Users/roman/.kalitka/kplitka-p3-f1-f2`; ветка `codex/p3-f1-f2-evidence`.
- Базовый и текущий commit: `a81cebda9b3d6d8511b3ebc542542499101da2fc`; commit не создавался.

## Изменения

| Файл | Изменение |
|---|---|
| `src/kp_plugin/docgen/protocol_v2.py` | Файловые ошибки доступа к шаблону и создания/записи/публикации возвращают `failed`. Ошибка очистки сохраняется отдельным issue с именем staging, типом и errno; прежние результаты не удаляются. |
| `tests/test_production_v2.py` | Добавлены позитивный публичный тест с синтетическими данными и регрессии mkdir, mkdtemp, записи, публикации, очистки и совместного отказа публикации/очистки. Существующие тесты не изменены. |
| `docs/tasks/p3-document-reliability/TASK.md` | Контракт и границы работы. |
| `docs/tasks/p3-document-reliability/IMPLEMENTATION_REPORT.md` | Настоящий отчёт. |

Изменений вне контракта и новых зависимостей нет.

## Проверки

- `uv run python scripts/check.py`: не запущена, `uv` отсутствует в PATH; установки не выполнялись.
- Указанный Python, `scripts/check.py`, `PYTHONPATH=src`, `TEMP` и `TMP` внутри `out`, `PYTEST_ADDOPTS=--ignore=out`: **exit 1**, lint PASS, package PASS, pytest **461 passed, 138 errors** из-за доступа к временным каталогам. Отчёт: `out/checks/20261210T204213706262Z-2bb1f1af/report.json`. `--ignore=out` исключает из сбора только созданные диагностические каталоги.
- Предыдущий запуск без `--ignore=out`: exit 1, pytest exit 2 на сборе четырёх недоступных каталогов `out`; `out/checks/20261210T204151032248Z-8b62f022/report.json`.
- Целевой `pytest tests/test_production_v2.py -q --basetemp=out/pytest-reliability-target`: exit 1; доступ к basetemp отклонён, pytest завершился ошибкой очистки. Успешный сценарий и регрессии с `tmp_path` не выполнены.
- Через публичный API с синтетической тестовой фикстурой воспроизведён фактический отказ записи и очистки: валидный по схеме `failed`, без артефактов, с двумя issues, включая имя недоступного staging. Exit 0 проверочного вызова.
- Ruff для изменённых файлов и `git diff --check`: exit 0.

## Диагностика и ограничения

`TEMP`/`TMP`, указывающие на существующий каталог внутри проекта, работают для выбора корня; Python создаёт каталог `mkdtemp`, но запись внутрь него вызывает `PermissionError`. `pytest --basetemp` аналогично создаёт недоступный каталог. Глобальные права и sandbox не менялись. В `out` остались диагностические каталоги, включая недоступные staging; об их успешной очистке не заявляем.

Успех DOCX/JSON, хеши и регрессии требуют повторного прогона в рабочей среде Windows. Синтетическая ссылка допуска не является одобрением P4. Реальные P2/P4, коммерческий gate, клиентская доставка и визуальная приёмка не проверялись. Результат не принят владельцем.

## Ручной прогон PowerShell

В терминале с доступом к временным каталогам, из корня проекта, без установки зависимостей:

```powershell
Set-Location 'C:\Users\roman\.kalitka\kplitka-p3-f1-f2'
$python = 'C:\Users\roman\.kalitka\kplitka\.venv\Scripts\python.exe'
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$tempRoot = Join-Path (Get-Location) 'out\manual-temp'
New-Item -ItemType Directory -Force -Path $tempRoot | Out-Null
$env:TEMP = $tempRoot
$env:TMP = $tempRoot
$base = Join-Path (Get-Location) ('out\manual-pytest-' + [guid]::NewGuid().ToString('N'))
& $python -m pytest tests/test_production_v2.py -q --basetemp=$base
$LASTEXITCODE
$env:PYTEST_ADDOPTS = '--ignore=out'
& $python scripts/check.py
$LASTEXITCODE
git diff --check
git status --short
```

Сохранить новый `report.json`, выведенный harness, и проверить коды всех шагов; не считать предыдущий зелёный отчёт доказательством для этих изменений.
