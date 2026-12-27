# Стенд toy-factory

Живой дымовой прогон фабрики на игрушечном репозитории: исполнитель —
движок `opencode` (FAC-001), ревью — через OpenRouter (FAC-002). Тот же путь
без сети и денег проверяет `tools/swarm/tests/test_factory_e2e.py` (FAC-010).

## Живой прогон

Платный. Два прошедших прогона с ревью через OpenRouter стоили $0.0055
(2026-12-27, 13 секунд работы: исполнитель $0.0008, ревью $0.0002,
подтверждающее ревью $0.0045) и $0.0047.

Нужны: OpenCode 1.x в `PATH`, ключ в `OPENROUTER_API_KEY` (отдельный ключ с
лимитом $0.5).

```sh
ZRG=/path/to/zairgrush
TOY=$(mktemp -d)/toy && mkdir -p "$TOY" && cd "$TOY"
git init -q
printf 'def add(a, b):\n    return a + b\n' > calc.py
cat > test_calc.py <<'PY'
import unittest

from calc import add


class T(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)
PY
printf '__pycache__/\n.swarm/\nswarm.toml\n' > .gitignore
git add -A && git commit -qm init
cp "$ZRG"/stands/toy-factory/swarm.toml .

"$ZRG"/tools/swarm/swarm-cli --root "$TOY" task add "Добавить mul(a, b) в calc.py" \
  --path calc.py --path test_calc.py \
  --acceptance "mul(3, 4) == 12, есть тест в test_calc.py"
"$ZRG"/tools/swarm/swarm-cli --root "$TOY" doctor
"$ZRG"/tools/swarm/swarm-cli --root "$TOY" run --limit 1
"$ZRG"/tools/swarm/swarm-cli --root "$TOY" report
```

В `swarm report`: задача в статусе «закрыта», в раундах вердикт `approve` и
подтверждающий раунд, нет записей о стопе по бюджету, квоте или недоступном
исполнителе. Цен отчёт по задаче не печатает — они в `metrics.jsonl`.

Проверить после прогона:

- `.swarm/metrics.jsonl`: у строки `phase = "implement"` есть `cost_usd` и нет
  `cost_unknown`;
- расход ключа на openrouter.ai совпадает с суммой `cost_usd` по порядку
  величины;
- в журнале активности OpenRouter только модели из `swarm.toml`.
