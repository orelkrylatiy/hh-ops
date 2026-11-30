# Подключение LLM

LLM в этом проекте не управляет расписанием и не решает, какие команды запускать. Она получает уже подготовленный контекст и генерирует текст для конкретной операции.

## Где Используется AI

| Задача | Конфиг | Runtime |
|---|---|---|
| сопроводительные письма | `openai_cover_letter` | `apply-vacancies --ai` / `scripts/apply.sh` |
| ответы работодателям | `openai_reply`, fallback `openai_cover_letter` | `scripts/reply.sh` |
| AI-фильтр вакансий | `openai_vacancy_filter` | `apply-vacancies --ai-filter ...` |
| капча | `openai_captcha` | browser authorization / apply captcha flow |

Генерация исходящих текстов использует общую HTTP-цепочку Humanizer. Настройки старого профильного клиента относятся только к оставшимся специализированным вызовам.

## Конфигурация

`config.json` хранится отдельно для каждого профиля. В Docker базовая директория обычно `/app/config`.

Минимальный пример:

```json
{
  "openai_cover_letter": {
    "api_key": "...",
    "base_url": "https://api.openai.com/v1/chat/completions",
    "model": "gpt-4o-mini",
    "temperature": 0.35,
    "max_completion_tokens": 600,
    "rate_limit": 30,
    "timeout": 45
  },
  "openai_reply": {
    "api_key": "...",
    "base_url": "https://api.openai.com/v1/chat/completions",
    "model": "gpt-4o-mini",
    "temperature": 0.35,
    "max_completion_tokens": 500,
    "rate_limit": 30,
    "timeout": 45,
    "max_retries": 3
  }
}
```

`base_url` должен быть полным OpenAI-compatible chat-completions endpoint.

## Генерация Ответов

Живой ответ всегда генерирует humanizer-framework (`FrameworkWriter.chat_reply`):
план, валидация и repair происходят внутри фреймворка, качество дополнительно
проверяет `reply_quality_issues`. Забракованный или провалившийся ответ — это
`None`: чат пропускается, статических шаблонных подстановок нет.

## Общая цепочка Humanizer

HH Ops вызывает `humanizer_framework.providers.default_provider()`, не
собирает собственную цепочку и не использует OpenCode для генерации текста.

Порядок по умолчанию: DeepSeek → Z.AI → OpenAI → Kimi. Если провайдер не
может завершить запрос, фреймворк пробует следующего; если исчерпаны все
варианты, исходящее сообщение не отправляется.

Единый источник настроек — [Humanizer .env.example](https://github.com/orelkrylatiy/humanizer-framework/blob/03589c21aec1dcfe56278be0378562a9f509c82c/.env.example).
[Реализация цепочки](https://github.com/orelkrylatiy/humanizer-framework/blob/03589c21aec1dcfe56278be0378562a9f509c82c/src/humanizer_framework/providers/default_chain.py).

По умолчанию читается .env HH Ops; для общего файла нескольких проектов
задайте `HUMANIZER_ENV_FILE=/absolute/path/to/humanizer-framework/.env`.
Экспортированные переменные имеют приоритет. Перезапустите процессы
после изменения конфигурации.

Модель, endpoint, timeout, thinking, reasoning, temperature и бюджет
токенов регулируются переменными HUMANIZER_*; отдельный YAML для той же
цепочки не нужен. Старые LLM_MODEL и HUMANIZER_OPENCODE_* больше не
управляют генерацией текста: перенесите нужные значения в HUMANIZER_*.
Не переносите ключи в отслеживаемые Git файлы.

Проверка фактической цепочки и генерации на синтетическом контексте:

```bash
python scripts/check_framework.py --purpose chat
python scripts/check_framework.py --purpose application
```

Эти команды не отправляют сообщения или отклики на HH. Они отличаются
от check_ai.py, который проверяет старый профильный API-конфиг.
Проверки доступа HH остаются отдельным контуром; для них предпочтительна
ручная проверка оператором.

## Проверка Конфига

Статическая проверка, без отправки данных модели:

```bash
python scripts/check_ai.py --purpose cover-letter
python scripts/check_ai.py --purpose reply
```

Проверка конкретного профиля:

```bash
python scripts/check_ai.py --purpose reply --profile account2
```

Реальный probe одним коротким запросом:

```bash
python scripts/check_ai.py --purpose reply --probe
```

`--probe` удобно запускать вручную после изменения provider/model. Его не нужно выполнять каждый час из cron.

## OpenAI / OpenRouter

Пример OpenAI:

```json
{
  "api_key": "...",
  "base_url": "https://api.openai.com/v1/chat/completions",
  "model": "gpt-4o-mini"
}
```

Пример OpenRouter:

```json
{
  "api_key": "...",
  "base_url": "https://openrouter.ai/api/v1/chat/completions",
  "model": "openai/gpt-4o-mini"
}
```

## Ollama

Проект ожидает OpenAI-compatible interface Ollama:

```bash
ollama serve
ollama pull qwen2.5:14b
```

```json
{
  "api_key": "ollama",
  "base_url": "http://localhost:11434/v1/chat/completions",
  "model": "qwen2.5:14b"
}
```

Нативный `/api/generate` имеет другой формат payload и для этого клиента не подходит.

Если приложение работает в Docker, `localhost` внутри контейнера означает сам контейнер. Если Ollama запущена на host-машине, укажи сетевой адрес, доступный контейнеру, либо запусти провайдер в общей Docker network.

## Промпты И Humanizer

Основные шаблоны:

- `prompts/cover_letter_frontend.txt`
- `prompts/reply_employer.txt`

Они запрещают длинные тире, placeholder'ы, канцелярит, типовые AI-переходы и излишне гладкий рекламный стиль.

Для autonomous replies prompt не является единственной защитой. `src/hh_applicant_tool/automation/reply_worker.py` дополнительно валидирует полученный текст. Если ответ содержит длинное тире, placeholder или явное AI-клише, worker делает одну corrective generation. Вторая неудача означает `skip`, а не отправку плохого сообщения.

Telegram больше не приписывается кодом в каждый ответ. Prompt разрешает его только когда это действительно следует из контекста.

## Privacy Dry-run

`reply.sh --dry-run` не отправляет историю переписки LLM-провайдеру. Он показывает deterministic preview и проверяет логику выбора чатов без утечки содержимого чатов внешней модели.

Live mode, естественно, передаёт текст последних сообщений выбранному LLM provider для генерации ответа.

## Диагностика

```bash
# AI config
python scripts/check_ai.py --purpose reply

# реальный provider probe
python scripts/check_ai.py --purpose reply --probe

# чат без отправки и без LLM
./scripts/reply.sh --dry-run --chats 20

# отклики без отправки (AI письмо генерируется)
./scripts/apply.sh --dry-run --limit 10 --pages 2
```

Если генерация упала или текст забракован, worker пропускает чат и run получает ошибку, как раньше. В JSON-статистике `scripts/reply_iterative_ai.py` поле `fallback` осталось как исторический счётчик (всегда 0).


## Учёт вызовов и токенов

Внешние вызовы HH Ops записывают только метаданные в
`logs/llm-usage.jsonl` (переопределение: HH_LLM_USAGE_PATH).
Для отключения: HH_LLM_USAGE=0. Файл локальный, не входит в Git.
Прямые HTTP-вызовы и CLI учитываются отдельно от событий Humanizer.
Нет ключей, промптов, ответов, изображений или идентификаторов аккаунтов.

```bash
python scripts/llm_usage_report.py --days 1
python scripts/llm_usage_report.py --days 7
python scripts/llm_usage_report.py --days 30 --prices config/llm-prices.json
```

Дни считаются по UTC. Неизвестный расход показывается отдельно, а не как
ноль. HTTP success означает полученный HTTP-ответ, не принятие результата
внешним сервисом. Стоимость из API учитывается только когда она передана.
Для приблизительной оценки можно создать локальный JSON с ценами USD за
миллион входных/выходных токенов, например:

```json
{"kimi-http/kimi-k3.1-pro": {"input": null, "output": null}}
```

Замените null фактическими тарифами из кабинета провайдера; без цен оценка
не рассчитывается. Оценка не учитывает отдельные скидки за кэширование,
пакеты или подписки. Reasoning-токены не суммируются повторно с выходными.
Поле native_cost — сумма переданного API/CLI cost без подтверждённой валюты; оно не прибавляется к USD. Точное списание сверяется с кабинетом провайдера. Старые логи не содержат
недостающие токены, восстановить исторические суммы нельзя.
Humanizer сохраняет собственную телеметрию в HUMANIZER_TELEMETRY_PATH.
Её можно включить в тот же отчёт без повторного подсчёта прямых вызовов:

```bash
python scripts/llm_usage_report.py --days 7 \
  --humanizer ~/.local/share/humanizer-framework/telemetry.jsonl --project hh-ops
```

Старые события Humanizer могут не содержать всех попыток; данные до
обновления неполные. Если в журнале имя проекта отличается, укажите его
фактическое значение или уберите --project для всех проектов.
`--path` позволяет явно выбрать файл HH Ops.
