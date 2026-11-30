# HH Ops monitoring

Рабочий checkout `main` содержит код и локальные журналы. Публичная ветка
`monitoring` содержит только обезличенные агрегаты. Git worktree позволяет
держать обе ветки открытыми одновременно, без переключения или pull при
публикации. Старые JSON в main удалены из текущего дерева; история Git остаётся.

## Источники и отчёты

- `logs/profiles/*.log`, `logs/cron.log`, `config/<profile>/log.txt*`, SQLite (read-only).
- `logs/llm-usage.jsonl`: локальная телеметрия Kimi, OpenCode, прямых API.
- `HUMANIZER_TELEMETRY_PATH` (по умолчанию ~/.local/share/humanizer-framework/telemetry.jsonl):
  телеметрия текстовой цепочки.
- `ops/latest.json` в monitoring: сегодняшние агрегированные результаты.
- `ops/daily/YYYY-MM-DD.json`: итоги за вчера и текущий день; вчера пересчитывается
  после полуночи.
- `ops/runtime.json`: приблизительные счётчики видимых процессов.
- `ops/llm-usage.json`: токены, известные и оценочные расходы за 1/7/30 дней UTC.

Сырые данные, ключи, PID, аргументы команд, названия профилей и произвольные
названия моделей остаются локально. Публичные агрегаты видны всем.
Отчёты содержат статистику по устойчивым псевдонимам `account-...`:
отклики, ответы, dry-run, ошибки и запуски. Это псевдонимизация, а не
гарантия анонимности. Секрет `logs/.monitor-profile-key` (0600) никогда
не публикуется. Сохраните его в локальном резервном копировании, иначе
псевдонимы поменяются. Поле profiles не включает глобальные события.
Счётчики отправок основаны на логах и могут быть неполными при их ротации.
Локальное сопоставление профилей с псевдонимами:

```bash
.venv/bin/python scripts/ops/monitor_snapshot.py --root "$PWD" --show-profile-aliases
```

Не публикуйте вывод этой команды или секретный файл.
Счётчики процессов не гарантируют прогресс и ограничены PID namespace.
Стоимость неизвестных запросов не равна нулю; сверяйте с кабинетом API.
Старые процессы не записывают новую телеметрию до обновления.

## Установка на VPS (один раз)

После безопасного обновления main и его Python-окружения:

```bash
cd ~/hh-ops
git fetch origin monitoring
git worktree add -b monitoring ~/hh-ops-monitoring origin/monitoring
git worktree list
bash scripts/ops/monitor_push.sh
bash scripts/ops/setup_monitor_cron.sh
crontab -l
```

Установщик меняет только мониторинговую строку cron, убирает старые
публикации/локальные отчёты из прежнего cron-блока для этого checkout.
По умолчанию запуск ежедневно в 02:30 по часовому поясу cron VPS.
Для свежих данных в течение дня:

```bash
bash scripts/ops/setup_monitor_cron.sh --every-2-hours
# Или каждые 30 минут:
bash scripts/ops/setup_monitor_cron.sh --every-30-minutes
```

Повторный запуск заменяет собственную строку, не дублирует её. Логи
publisher: `logs/ops-monitor.log`. Git credentials должны работать
без интерактивного ввода. При отклонённом push коммит остаётся локально:
никакого автоматического pull, reset или force-push. Не редактируйте
monitoring из других checkout. Docker cron не публикует данные.

Переопределения: OPS_RUNTIME_ROOT, OPS_MONITOR_DIR, OPS_PYTHON, CONFIG_DIR,
HH_LLM_USAGE_PATH, HUMANIZER_TELEMETRY_PATH, OPS_TIMEZONE. Для нестандартных
путей передавайте нужные переменные в cron явно. Сборщик можно запускать из
отдельного checkout; worktree должен принадлежать рабочему репозиторию.

## Локальная диагностика

```bash
python3 scripts/ops/daily_report.py --date today
python scripts/llm_usage_report.py --days 7
```

Локальный daily_report сохраняет подробные профили в logs/ops/ (или
--output-dir), не публикует их. Telegram-бот использует тот же сборщик
с временной выходной папкой. Pre-commit выполняет только quality checks.
