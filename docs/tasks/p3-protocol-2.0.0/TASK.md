# Контракт задачи P3-2.0.0: протокольные адаптеры needs/document

Статус: реализация опубликована в a81cebda9b3d6d8511b3ebc542542499101da2fc; исходный контракт сохранён ниже.

## Исходная точка

- Владелец задачи: пользователь проекта.
- Агент-разработчик / модель: назначается владельцем отдельно.
- Рабочая папка: `C:/Users/roman/.kalitka/kplitka-p3-f1-f2`.
- Ветка: `codex/p3-f1-f2-evidence`.
- Базовый commit: `a05a0abbe71d813784d5b93a227bfd234b42455c`.
- Git status перед подготовкой TASK: чистый.
- Связанная работа: Р3 P3; утверждённые описания протокола —
  `docs/tasks/r1-integration-contract/INTEGRATION_CONTRACT.md`.

## Цель и входы

Добавить P3-owned локальный API-слой для входов/выходов протокола 2.0.0 и
реализовать преобразование существующих результатов извлечения/подбора в
`Needs` и `Selection`, а готового результата P2 и данных P4 — в
`DocumentData`, `Summary` и `DocumentResult`. Старые внутренние модели
переиспользовать через явные адаптеры; не считать их wire-форматом 2.0.0.

Канонический контракт: поля, required/nullability, вложенные типы, enum,
ошибки и семантические инварианты в `INTEGRATION_CONTRACT.md`, версия
`2.0.0`. Не добавлять поля или значения, не меняя major-версию. Схему,
встроенную в Markdown под `R1.2_PROTOCOL_START`, перенести в ресурс пакета
без семантических изменений; тестом проверять тождество извлечённой и
упакованной схем. Для проверки использовать уже имеющиеся `jsonschema`,
Pydantic и `python-docx`; новые зависимости не нужны.

Существующие компоненты для повторного использования:
- Needs: `NeedsExtractor`, `CustomerNeeds`, `CustomerNeedItem`,
  `EvidenceRef`, `build_clarifications`, `apply_clarification_answer`.
- Selection: `select_products`, `SelectionResult`, `assess_selection` и
  существующие provenance/source типы.
- Публикация: безопасные локальные паттерны `production.py`; presentation
  адаптировать к `docgen.builder` только с проверкой полного равенства сумм.
- Результат P2 только принимать и валидировать; не вычислять и не
  переокруглять его в P3.

## Разрешённая область

Разрешено создавать/изменять только:
- `src/kp_plugin/llm/protocol_v2.py` — строгая проверка wire-конвертов и
  P3-адаптеры для Needs/Selection и document-facing объектов.
- `src/kp_plugin/production_v2.py` — отдельный вызываемый Python API для
  протокола 2.0.0; не заменять и не переинтерпретировать legacy CLI.
- `src/kp_plugin/docgen/summary.py` — реализация Summary из того же снимка.
- `src/kp_plugin/docgen/protocol_v2.py` — P3 educational rendering и
  формирование метаданных DocumentResult с атомарной публикацией комплекта.
- `src/kp_plugin/schemas/protocol-2.0.0.schema.json` — точная упакованная
  копия канонической JSON Schema из INTEGRATION_CONTRACT.
- `pyproject.toml` — только включение JSON Schema как package data; не менять
  версии или список зависимостей.
- `tests/test_protocol_v2.py` — новые тесты схемы, маппинга и инвариантов.
- `tests/test_production_v2.py` — новые тесты P3 API, ошибок и публикации.
- `docs/tasks/p3-protocol-2.0.0/TASK.md`.
- `docs/tasks/p3-protocol-2.0.0/IMPLEMENTATION_REPORT.md`.

Разрешено читать, но не изменять: `src/kp_plugin/llm/needs.py`,
`clarify.py`, `selection.py`, `selection_bridge.py`, `p2_adapter.py`,
`p4_catalog.py`, `cases.py`; `src/kp_plugin/orchestrator.py`,
`production.py`, `contracts.py`, `engine/result.py`, `engine/calculation.py`;
`src/kp_plugin/docgen/builder.py`, `gate.py`, `corporate.py`; относящиеся
тесты, `INTEGRATION_CONTRACT.md`, `requirements_registry.md` и профили только
в объёме чтения разрешённых фикстур.

Не трогать: P1 shared `contracts.py`; P2 engine, `p2_adapter.py`, денежные
формулы/округление; P4 loaders, профили, эталоны и business rules; legacy
`production.py`/`orchestrator.py`; `docgen/gate.py`; существующие тесты;
плагины/runtime installer и transport/CLI. Не менять commercial gate,
статусы или критерии допуска. Новые зависимости запрещены. Существующие
тесты менять запрещено. Commit/push/merge/rebase/PR не входят в задачу.

## Критерии приёмки

- [ ] Все поддержанные wire-объекты валидируются по точной JSON Schema
  `2.0.0`; неизвестные поля, версии и enum отклоняются структурированной
  ошибкой без fallback к legacy-значениям.
- [ ] `Needs` сохраняет raw_text/source refs, каждую позицию, known/unknown/
  conflict, вопросы, ответы и evidence; request/answer quote совпадает с
  исходным Unicode span. Неподтверждённое не становится известным при
  сериализации.
- [ ] `Selection` имеет ровно одну запись на позицию Needs; идентичность
  товара, candidate IDs, причины, неизвестное и вопросы сохраняются. Нельзя
  молча подменить товар или отбросить позицию.
- [ ] P3 принимает только валидный `calculation_result` 2.0.0 с согласованными
  refs/revision и переносит `CalculatedBody` в `DocumentData` и `Summary`
  без пересчёта/округления; обе копии структурно равны исходному результату.
- [ ] `DocumentData` и `Summary` содержат обязательные refs, фиксированную
  educational marking, `client_offer=false`, source refs и unresolved
  issues. Шаблон/кейсы берутся только из валидированного профиля; отсутствующее
  основание не подставляется.
- [ ] `DocumentResult` генерирует ровно артефакты DOCX и summary JSON с
  корректными MIME, хешами и относительными POSIX resource paths. Публикация
  атомарна; blocked/failed не оставляет успешного или частичного комплекта.
- [ ] Без явно проверенного evidence доставки `delivery_state=not_verified`
  и `delivery_evidence_ref=null`; локальное создание/открытие не объявляется
  получением файла человеком.
- [ ] Неоднозначный/неполный P1/P2/P4 input возвращает контрактный issue,
  component_error или blocked status; денег нет при неверном протоколе,
  результатах P2 без точной связи или неподтверждённых ресурсах.
- [ ] Ни P3 API, ни renderer не запускают P2 на каждую строку, не вычисляют
  скидки/налоги/контейнеры/логистику, не преобразуют суммы и не меняют
  коммерческий gate.
- [ ] Legacy `production.py`, `run_flow`, существующие модели/тесты и
  пользовательский CLI сохраняют прежнее поведение; новый API не объявляется
  установленным client runtime.
- [ ] Добавлены новые тесты положительных/отрицательных envelope cases,
  межобъектных refs/revision, полного сохранения позиций, равенства расчётов,
  atomic publish/failure cleanup и неизменности gate.
- [ ] Выполнены `uv run python scripts/check.py` и `git diff --check`.
- [ ] Изменены только перечисленные файлы; dependencies не изменены.

Численные эталоны и бизнес-правила: только согласованные определения в
`INTEGRATION_CONTRACT.md` и `BUSINESS_DECISIONS.md`; P3 не задаёт и не
корректирует суммы. Семантическое соответствие P2 отдельно не доказывать
фиктивными P3-тестами.

## Зависимости и ограничения для Матвея

- **P1:** описание 2.0.0 и схема существуют в `INTEGRATION_CONTRACT.md`, но
  ACK потребителей Р2/Р3/Р4 в реестре не поставлен. P3 фиксирует точный schema
  snapshot и не меняет shared contract. Отличия/предложения вынести Матвею;
  не добавлять поля по собственной инициативе.
- **P2:** текущий `p2_adapter.py` допускает одну позицию и legacy результат,
  `engine/result.py` остаётся заглушкой. P3 принимает готовый protocol
  `CalculationResult`; до выдачи такого объекта реальным P2 production-стык
  блокируется. Запрещено обходить лимит циклом одиночных расчётов или
  переименовывать legacy raw output в протокол 2.0.0.
- **P4:** текущий `P4Catalog` читает каталог/остатки и ссылки на кейсы, но не
  предоставляет весь protocol Profile, подтверждённое содержимое кейсов,
  шаблон и одобренный набор данных. Без них production `DocumentResult`
  остаётся blocked; синтетические фикстуры допустимы только для структурных
  тестов и не доказывают одобрение/коммерческую применимость.
- **P5/Matvey:** установленный client runtime, CLI transport, функциональная
  проверка сотрудником, approved profile, независимые эталоны Р4, получение
  пользователем и открытие DOCX не входят в этот P3 TASK. Их перечислить в
  implementation report как handoff limits; не выдавать schema/conformance
  тесты за end-to-end пользовательскую приёмку.

Эти интеграционные ограничения не разрешают ослаблять блокировки. Если без
решения P1/P2/P4 нельзя сохранить точные semantics 2.0.0, остановить именно
затронутый стык и зафиксировать блокер, не менять контракт или gate.

## Требуемый результат

Только перечисленные изменения, новые регрессии, заполненный
`IMPLEMENTATION_REPORT.md` с текущими кодами exit, путём к собственному
`report.json`, точной схемой/версиями, интеграционными ограничениями и diff.
Не объявлять работу принятой: это решение владельца.
