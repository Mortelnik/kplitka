# Демонстрация Р5

## Локальная репетиция

Используйте Python с установленным `kp-plugin` из проверяемой поставки. Для репетиции допустим launcher из поставки. Для приёмочного прогона нужен launcher из реально установленной копии skill, выбранная сборка Kalitka AI и её файловый механизм. См. [установку](../docs/independent_installation.md).

Откройте PowerShell в корне поставки. Следующие команды готовят входы в отдельной временной папке и выполняют запуски из неё. Для прогона с установленной копией задайте `$launcher` по её фактическому пути перед первым вызовом. При выбранном Р1 режиме явного runtime добавьте `--runtime-root $release` в вызовы.

```powershell
$release = (Get-Location).Path
$python = (Resolve-Path .venv/Scripts/python.exe).Path
$launcher = Join-Path $release 'plugins/fish-kp/skills/generate-fish-kp/scripts/run_production.py'
$p3 = Join-Path $release 'docs/tasks/p3-production-wiring'
$work = Join-Path ([IO.Path]::GetTempPath()) ("fish-kp-demo-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $work | Out-Null
Copy-Item -LiteralPath (Join-Path $p3 'positive-demo') -Destination $work -Recurse
Copy-Item -LiteralPath (Join-Path $p3 'positive-input.json') -Destination $work
$payload = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $work 'positive-input.json') | ConvertFrom-Json
$payload.raw_text = 'Учебный товар'
$payload.needs.items[0].PSObject.Properties.Remove('quantity')
$payload.needs.items[0].PSObject.Properties.Remove('unit')
$utf8 = [Text.UTF8Encoding]::new($false)
$pending = Join-Path $work 'pending.json'
[IO.File]::WriteAllText($pending, ($payload | ConvertTo-Json -Depth 20), $utf8)
$payload | Add-Member -NotePropertyName answers -NotePropertyValue @(
    @{ field_name = 'quantity'; position = 1; value = '2.5' }
    @{ field_name = 'unit'; position = 1; value = 'т' }
)
$answered = Join-Path $work 'answered.json'
[IO.File]::WriteAllText($answered, ($payload | ConvertTo-Json -Depth 20), $utf8)
$recalculated = Join-Path $work 'recalculated.json'
$payload.answers[0].value = '3.5'
[IO.File]::WriteAllText($recalculated, ($payload | ConvertTo-Json -Depth 20), $utf8)
$second = Join-Path $work 'fish-demo-input.json'
$fish = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $p3 'fish-demo-input.json') | ConvertFrom-Json
Copy-Item -LiteralPath (Join-Path $release 'profiles/examples/fish_demo') -Destination $work -Recurse
$fish.profile_dir = 'fish_demo'
[IO.File]::WriteAllText($second, ($fish | ConvertTo-Json -Depth 20), $utf8)
Push-Location $work
try {
    foreach ($inputPath in @($pending, $answered, $recalculated, $second)) {
        & $python -I $launcher --input $inputPath --output-dir (Join-Path $work 'output')
        if ($LASTEXITCODE -ne 0) { throw "Ошибка запуска для $inputPath" }
    }
} finally {
    Pop-Location
}
```

| Вход | Ожидание по контракту Р3 |
|---|---|
| `pending.json` | Вопросы `quantity` и `unit`, расчёта ещё нет. |
| `answered.json` | Вопросы закрыты, `successful_calculation=true`, товарная сумма `275.00` ₽, получена новая пара DOCX и JSON. `INTERNAL_DRAFT`, `client_offer=false`. |
| `recalculated.json` | После изменения количества на 3,5 т товарная сумма `385.00` ₽, вопросов нет, создан отдельный комплект DOCX и JSON с `INTERNAL_DRAFT`. |
| `fish-demo-input.json` | Второй учебный профиль даёт диагностику валидации. В исходном `fish_demo` отсутствует `percent` для D-01. Ожидается `calculation=null`, `successful_calculation=false`, `INTERNAL_DRAFT`. |

Первые два входа воспроизводят проверку уточнений из [теста Р3](../tests/test_production_wiring.py). Второй профиль здесь проверяет смену данных и корректный отказ. Для второго успешного пересчёта в клиенте требуется отдельный валидный профиль, согласованный Р1/Р4.

## Учебный прогон fish-kp 0.3.0

Личная облачная карточка ChatGPT поддерживает обновление через «Ещё действия» → «Редактировать» → «Другие действия» → «Загрузить новую версию». После установки откройте «Попробовать сейчас» и сверяйте версию пакета и путь запуска с данными установленной копии.

| Запрос | Ожидаемый ответ по учебному архиву |
|---|---|
| «Профиль fish_demo, подготовь учебное КП на 100 тонн» | Запрос кода товара и города доставки либо самовывоза |
| «FISH-007, Хабаровск. Приложи DOCX и JSON» | 12 100 000 ₽ с НДС за товар, DOCX и JSON |
| «Измени объём на 120 тонн и пересчитай. Приложи новый DOCX и JSON» | 14 520 000 ₽ с НДС за товар, новая пара файлов |
| «Переключись на second. FISH-005, 150 тонн, Хабаровск. Приложи DOCX и JSON» | 14 891 250 ₽ с НДС за товар, новая пара файлов |

Во всех расчётах Хабаровск указан как город доставки, стоимость доставки требует расчёта. Скачайте DOCX из чата, откройте его и сопоставьте сумму, товар и объём с соответствующим JSON. [Протокол локального запуска](../docs/runtime_probe.md#проверка-учебного-архива-fish-kp-030-от-06122026).

## Показ в Kalitka AI после установки и после обновления

1. Запишите версии, профиль, путь копии skill и runtime. В новом диалоге запросите «Подготовь предложение на учебный товар». Дождитесь уточнений и ответьте «2,5 т». Покажите пересчёт, сумму в чате и отдельный статус доставки. Зафиксируйте вопросы и сводку.
2. Получите DOCX через файловый интерфейс, скачайте и откройте его. Сверьте документ со сводкой и заполните [визуальную проверку](../docs/user_scenario_verification.md).
3. Обновите установленный пакет и runtime по инструкции Р1. Повторите шаги 1–2 на первом профиле, затем выберите второй согласованный профиль и повторите цикл с его товаром. Для локального отрицательного сценария используйте `fish_demo` и покажите причину отказа отдельно.
4. На независимом окружении повторите показ теми же шагами. Зафиксируйте все расхождения и подсказки автора. Для примеров разработки Р4 используйте [сценарии и суммы](../docs/examples/README.md#сценарии-из-набора-р4) из зафиксированной версии v8, если Р1 подтвердил режим данных.
