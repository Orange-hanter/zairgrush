# Фабричный стенд

Claude ставит задачи и ревьюит, DeepSeek через OpenRouter пишет код.
Обоснование решений — [17-code-factory-plan.md](../../17-code-factory-plan.md),
ключи — [08-operators-guide.md](../../08-operators-guide.md), §2.

Здесь эталон `swarm.toml`. Блоки с пометкой «СВОЁ» (гейт, лейны,
`protected_paths`) обязаны измениться под репозиторий.

## 1. Развернуть

```sh
ZRG=/path/to/zairgrush
STAND=~/work/<проект>-factory

git clone <репозиторий> "$STAND"        # отдельный клон, не рабочий чекаут
cd "$STAND" && git switch -c factory/<очередь>
cp "$ZRG"/stands/factory/swarm.toml .
printf 'swarm.toml\n.swarm/\n' >> .git/info/exclude
# зависимости проекта: npm ci, uv sync и т. п.
"$ZRG"/tools/swarm/swarm-cli --root "$STAND" doctor
"$ZRG"/tools/swarm/swarm-cli --root "$STAND" doctor --live
```

`doctor --live` шлёт по одному крошечному платному запросу на модель и
называет ответившего провайдера. Если провайдер сменился или исчез, `order` и
`price` правятся в `[openrouter.models]`.

Нужны `opencode` 1.x и `claude` в `PATH`, ключ — в `OPENROUTER_API_KEY`.
Ключ — отдельный, с лимитом: им платит только исполнитель, поэтому лимит может
быть меньше `total_budget_usd`, который считает и Claude.

## 2. Перед первой задачей

1. **Гейт зелёный на нетронутом дереве.** Красный baseline не даёт задаче
   стартовать.
2. **Лейн `boot`** поднимает приложение и завершается сам, без внешних
   сервисов: сборка зависимостей, генерация OpenAPI, `--help` — что в проекте
   есть. Юниты не ловят непереданную зависимость.
3. **`protected_paths`** называет всё, что исполняет гейт: скрипты, конфиги
   тестов, линтера и сборки.
4. **`openrouter.code = "allow"`** означает, что код репозитория уходит
   провайдеру. Умолчание — `deny`: на чужом коде это решает владелец.

## 3. Очередь

Задачи живут в cod-doc проекта; их ставит сессия Claude Code вместе с
владельцем по §3.5 документа 17. Открытое решение оформляется вопросом
cod-doc, и задача ждёт ответа.

1. Сессия читает код и пишет `plan.json`: `source_ref` — ID задачи cod-doc,
   приёмка — дословно, факты — ссылками `файл:строка`, отброшенное — в
   `dropped_acceptance` с причиной.
2. `swarm plan --from plan.json --dry-run`: неверные ссылки и слабые места
   постановки видны до прогона.
3. Владелец смотрит план; затем `swarm plan --from plan.json --goal "…"`.
4. `swarm run --limit 1` — первая задача отдельно, дальше `swarm go`.

## 4. После прогона

1. `swarm report`, `swarm findings --open`, `swarm inbox`.
2. Сессия сверяет каждый коммит с приёмкой задачи в cod-doc и закрывает её
   там с SHA. Статус `done` в очереди петли её не закрывает.
3. Ветка сливается обычным путём проекта. Стенд сам ничего не пушит.

## 5. Без Claude в ревью

Запасной вариант, когда у Claude кончилась квота: `review_engine =
"openrouter"`, `review_model = "mistralai/mistral-5-flash"`, `confirm_model =
"moonshotai/kimi-k3.1-pro"`, обе модели — в `[openrouter.models]`; готовые
записи лежат в [стенде toy-factory](../toy-factory/swarm.toml). `confirm_lens`
работает и там. Тогда ключ платит за весь прогон, и его лимит должен
покрывать `total_budget_usd`.
