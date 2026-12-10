# Отчёт разработчика: финальный DOCX P3

Статус: ручной harness прошёл; содержание исправленного демонстрационного КП проверено владельцем. Решение о приёмке — за владельцем.

## Контекст и изменения

Контракт: `docs/tasks/p3-final-docx/TASK.md`; ветка `codex/p3-f1-f2-evidence`, базовый HEAD `57e37ef26d621e32e486671768e43f3e024258ab`.

| Файл | Изменение |
|---|---|
| `src/kp_plugin/docgen/protocol_v2.py` | Русскоязычные итоги и расходы, формат ставок и сумм, читаемый заголовок таблицы; значения копируются без пересчёта. |
| `tests/test_p3_final_docx.py` | Проверки рендера, пересборки, прежних артефактов и отказа устаревшего снимка. |
| `docs/tasks/p3-final-docx/TASK.md`, `IMPLEMENTATION_REPORT.md` | Контракт и отчёт. |
| `docs/handoff/p3/P3_FINAL_REPORT.md`, `P3_TEST_REPORT.md` | Финальная передача и актуализация статуса исторического отчёта. |
| TASK и IMPLEMENTATION_REPORT трёх задач `p3-protocol-2.0.0`, `p3-document-reliability`, `p3-personalization-cases` | Статусы и позднейшие результаты без удаления исторических ошибок. |

Новых зависимостей, правок схемы, gate, P1/P2/P4/P5, профилей и существующих тестов нет.

## Проверки и демонстрация

- `uv run python scripts/check.py`: `uv` отсутствует в PATH; зависимости не устанавливались.
- Целевой pytest: exit 1 из-за `PermissionError` доступа к `out/p3-final-pytest`; тесты с `tmp_path` и завершающая очистка заблокированы.
- Прямой вызов новой регрессии оформления через существующий Python и обычную папку: exit 0. Прямой вызов builder/document_v2 подтвердил копирование нового синтетического результата и отклонение устаревшего снимка: exit 0. Это не проверка успешной атомарной публикации двух комплектов.
- Первоначальный синтетический DOCX: `out/p3-final-visual/educational-synthetic.docx`, сформирован прямым вызовом renderer с синтетическим шаблоном и структурной фикстурой. Реальное P4 одобрение и реальный P2 отсутствуют.
- Владелец визуально проверил первую версию и указал на узкие столбцы и повтор причины. Таблица разделена на два пятиколоночных блока с заданной шириной, итог выделен жирным, повтор убран. Новая версия: `out/p3-final-visual-v2/educational-synthetic.docx`; её демонстрационный шаблон альбомный. Структурные проверки ширин, жирного итога, отсутствия повтора и регрессия исходных значений прошли; содержание исправленной версии проверено владельцем, повторная визуальная проверка страниц не подтверждена.
- Полный `scripts/check.py` через существующий Python и `PYTEST_ADDOPTS=--ignore=out`: exit 1; lint и package — exit 0, pytest — exit 1, **464 passed, 142 errors** из-за доступа к временным каталогам. Отчёт: `out/checks/20261210T221804647260Z-a893bec8/report.json`. Git status при проверке не изменился. `git diff --check`: exit 0.
- После исправления оформления полный harness повторён: exit 1; lint и package — exit 0, pytest — exit 1, **464 passed, 142 errors** при доступе к временным каталогам. Отчёт: `out/checks/20261210T223930234043Z-a816daf8/report.json`; структурная проверка новой таблицы и прямой прогон регрессии рендера — exit 0.
- Ручной полный harness после последнего изменения оформления: **606 passed in 42.72s**, lint/package/pytest — exit 0, общий результат успешный. Отчёт: `out/checks/20261210T224504999820Z-d66c3efd/report.json`; Git status до и после совпадает.
- По сообщению владельца содержание исправленного демонстрационного КП проверено; повторная визуальная проверка страниц не подтверждена.

## Ограничения

Суммы условного CalculationResult во второй фикстуре изменены вручную только для структурной проверки переноса; они не являются расчётом P2 или эталоном. Публичное создание двух комплектов и сохранность старого проверены синтетическими тестами в ручном полном harness. Реальные P2/P4, доставка клиенту, коммерческая приёмка и повторная визуальная проверка страниц остаются неподтверждёнными.

## Ручная проверка в PowerShell

```powershell
Set-Location 'C:\Users\roman\.kalitka\kplitka-p3-f1-f2'
$python = 'C:\Users\roman\.kalitka\kplitka\.venv\Scripts\python.exe'
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$tempRoot = Join-Path (Get-Location) 'out\manual-p3-final-temp'
New-Item -ItemType Directory -Force -Path $tempRoot | Out-Null
$env:TEMP = $tempRoot
$env:TMP = $tempRoot
$base = Join-Path (Get-Location) ('out\manual-p3-final-pytest-' + [guid]::NewGuid().ToString('N'))
& $python -m pytest tests/test_p3_final_docx.py tests/test_p3_personalization_cases.py tests/test_production_v2.py tests/test_protocol_v2.py -q --basetemp=$base
$LASTEXITCODE
$env:PYTEST_ADDOPTS = '--ignore=out'
& $python scripts/check.py
$LASTEXITCODE
git diff --check
```

Сохранить новый путь `report.json` и фактические коды. Не считать предыдущий зелёный harness доказательством для текущих изменений.
