# Упаковка плагина (Р1.7)

Содержимое финального пакета: манифест, тестовый каталог плагинов, инструкции подключения, пример запроса.

Portable-манифест находится в `plugins/fish-kp/plugin.json`; skill в
`plugins/fish-kp/skills/generate-fish-kp/`; каталог в
`.agents/plugins/marketplace.json`. Форматы взяты из
[Package your plugin](https://developers.openai.com/plugins/build/plugins).

## Сборка из зафиксированной ревизии

```text
uv run python packaging/build_release.py --ref <commit> --version 0.9.0
```

Архив в `out/releases/` включает локальный каталог плагинов, skill, wheel
ядра, `uv.lock`, инструкцию и один вымышленный сценарий. `release.json`
фиксирует исходный commit, версию плагина и файл wheel. Без `--version`
сборка берёт версию из Git-манифеста. Версия wheel задаётся в `pyproject.toml`.

Список файлов поставки задан в `build_release.py`. Материалы импорта задач,
исторические инструкции, тесты и локальные артефакты остаются в рабочем
репозитории или на диске согласно их текущим правилам хранения. Для
установки см. `INSTALL.md`. Авторы и лицензия определяются командой до релиза.

Способ установки и выполнение кода именно в Kalitka AI остаются проверкой.
Смотрите `docs/runtime_probe.md`. Не добавляйте готовую совместимость в
README до протокола реальной проверки.
