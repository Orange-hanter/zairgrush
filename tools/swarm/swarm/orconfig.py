"""Настройки OpenRouter из swarm.toml: разбор, проверка, цена (FAC-002).

Модуль чистый: сети здесь нет. Списки ключей закрыты по тому же доводу,
что KNOWN_CONFIG_KEYS: опечатка (`zrd = true`) не имеет права молча
стать умолчанием и отправить код туда, куда его не отпускали.
"""
import math
import os
import pathlib
import re
import sys
import urllib.parse
from dataclasses import dataclass
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import engines  # noqa: E402 — каталог добавлен строкой выше
import triage  # noqa: E402

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_KEY_ENV = "OPENROUTER_API_KEY"
DEFAULT_MAX_TOKENS = 16000
REVIEW_ENGINES = ("claude", "openrouter")
# audit и arbiter зарезервированы: их ключи добавят FAC-012 и FAC-013.
ROLES = ("review", "confirm", "audit", "arbiter")

TABLE_KEYS = frozenset(
    {"code", "data_collection", "zdr", "key_env", "base_url", "models",
     "pass_env"})
MODEL_KEYS = frozenset(
    {"order", "allow_fallbacks", "quantizations", "reasoning", "price",
     "max_tokens"})


@dataclass(frozen=True)
class ModelSpec:
    order: list[str]
    allow_fallbacks: bool
    quantizations: list[str]
    reasoning: dict[str, Any] | None
    price: tuple[float, float, float]
    max_tokens: int


def engine_for(config: dict[str, Any], role: str,
               confirming: bool = False) -> str:
    """Движок роли: `<role>_engine` -> `review_engine` -> claude."""
    value = config.get(f"{role}_engine", config.get("review_engine", "claude"))
    if confirming:
        value = config.get("confirm_engine", value)
    if value not in REVIEW_ENGINES:
        msg = (f"движок ревью {value!r} — не движок. "
               f"Допустимо: {', '.join(REVIEW_ENGINES)}")
        raise engines.EngineError(msg)
    return str(value)


def _strings(value: Any) -> bool:
    return (isinstance(value, list)
            and all(isinstance(x, str) and x for x in value))


def _price(value: Any) -> bool:
    return (isinstance(value, list) and len(value) == 3
            and all(isinstance(x, int | float) and not isinstance(x, bool)
                    and math.isfinite(x) and x >= 0 for x in value))


def safe_url(value: Any) -> bool:
    """Ключ едет в заголовке: открытым текстом — только на свою машину."""
    if not isinstance(value, str):
        return False
    try:
        url = urllib.parse.urlsplit(value)
    except ValueError:
        return False
    if url.username or url.password or not url.hostname:
        return False
    return url.scheme == "https" or (
        url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost"))


def _model_problems(slug: str, record: Any) -> list[str]:
    where = f'[openrouter.models."{slug}"]'
    if not isinstance(record, dict):
        return [f"{where}: ожидается таблица"]
    out = [f"{where}: незнакомый ключ {k}"
           for k in sorted(set(record) - MODEL_KEYS)]
    if not (_strings(record.get("order")) and record["order"]):
        out.append(f"{where}: order — непустой список строк, обязателен")
    if not _price(record.get("price")):
        out.append(f"{where}: price — [вход, выход, чтение кэша], обязателен")
    if not isinstance(record.get("allow_fallbacks", False), bool):
        out.append(f"{where}: allow_fallbacks — true или false")
    if not _strings(record.get("quantizations", [])):
        out.append(f"{where}: quantizations — список строк")
    if not isinstance(record.get("reasoning", {}), dict):
        out.append(f"{where}: reasoning — таблица")
    tokens = record.get("max_tokens", DEFAULT_MAX_TOKENS)
    if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
        out.append(f"{where}: max_tokens — целое больше нуля")
    return out


def role_models(config: dict[str, Any], role: str) -> list[Any]:
    """Все модели, которые роль может получить (порядок — как у жребия)."""
    confirm = role == "confirm"
    arms = config.get(f"{'review' if confirm else role}_arm_pool")
    if confirm:
        arms = config.get("confirm_arm_pool", arms)
    if arms and isinstance(arms, list):
        out = [a.get("model") if isinstance(a, dict)
               else a[0] if isinstance(a, list) and a else a for a in arms]
    else:
        pool = config.get(f"{'review' if confirm else role}_model_pool")
        if confirm:
            pool = config.get("confirm_model_pool", pool)
        if pool and isinstance(pool, list):
            out = list(pool)
        else:
            out = [config.get(f"{role}_model", config.get("review_model"))]
    if role == "review":
        cheap = triage.cheap_arm(config)
        if cheap is not None and cheap[0]:
            out.append(cheap[0])
    return out


def validate(config: dict[str, Any]) -> list[str]:
    """Все проблемы настройки, по строке на каждую. Пусто — годна."""
    out: list[str] = []
    table = config.get("openrouter", {})
    if not isinstance(table, dict):
        return ["[openrouter]: ожидается таблица"]
    out += [f"[openrouter]: незнакомый ключ {k}"
            for k in sorted(set(table) - TABLE_KEYS)]
    for key in ("code", "data_collection"):
        if table.get(key, "deny") not in ("deny", "allow"):
            out.append(f'[openrouter]: {key} — "deny" или "allow"')
    if not isinstance(table.get("zdr", False), bool):
        out.append("[openrouter]: zdr — true или false")
    if not _strings(table.get("pass_env", [])):
        out.append("[openrouter]: pass_env — список имён переменных")
    # Значение не печатается: сюда по ошибке вписывают сам ключ.
    env_name = table.get("key_env", DEFAULT_KEY_ENV)
    if not (isinstance(env_name, str)
            and re.fullmatch(r"[A-Z_][A-Z0-9_]*", env_name)):
        out.append("[openrouter]: key_env — имя переменной окружения")
    if not safe_url(table.get("base_url", DEFAULT_BASE_URL)):
        out.append("[openrouter]: base_url — https:// (http — только localhost)")
    models = table.get("models", {})
    if not isinstance(models, dict):
        out.append("[openrouter.models]: ожидается таблица")
        models = {}
    for slug, record in models.items():
        out += _model_problems(slug, record)
    for role in ROLES:
        try:
            engine = engine_for(config, role, confirming=role == "confirm")
        except engines.EngineError as e:
            out.append(f"{role}: {e}")
            continue
        if engine != "openrouter":
            continue
        spare = config.get("review_fallback_model")
        for slug in role_models(config, role) + ([spare] if spare else []):
            if not isinstance(slug, str) or not slug:
                out.append(f"{role}: для openrouter не задана модель")
            elif slug not in models:
                out.append(f'{role}: модели "{slug}" нет в [openrouter.models]')
    return list(dict.fromkeys(out))


def _table(config: dict[str, Any]) -> dict[str, Any]:
    table = config.get("openrouter", {})
    return table if isinstance(table, dict) else {}


def allowed(config: dict[str, Any]) -> bool:
    """Отпущен ли код стенда в OpenRouter. Умолчание — нет."""
    return _table(config).get("code") == "allow"


def pass_env(config: dict[str, Any]) -> list[str]:
    """Секреты, которые оператор отдаёт процессу исполнителя по имени."""
    names = _table(config).get("pass_env", [])
    # Строка вместо списка пропустила бы всё, что является её подстрокой.
    if not _strings(names):
        msg = "[openrouter]: pass_env — список имён переменных"
        raise engines.EngineError(msg)
    return list(names)


def base_url(config: dict[str, Any]) -> str:
    """Адрес, на который уходят ключ и код; небезопасный — отказ."""
    url = _table(config).get("base_url", DEFAULT_BASE_URL)
    if not safe_url(url):
        msg = "[openrouter]: base_url — https:// (http — только localhost)"
        raise engines.EngineError(msg)
    return str(url).rstrip("/")


def model(config: dict[str, Any], slug: str) -> ModelSpec:
    models = _table(config).get("models")
    record = models.get(slug) if isinstance(models, dict) else None
    problems = ([f'модели "{slug}" нет в [openrouter.models]']
                if record is None else _model_problems(slug, record))
    if problems:
        raise engines.EngineError("; ".join(problems))
    assert record is not None  # noqa: S101 — для mypy: без записи есть проблема
    price = record["price"]
    return ModelSpec(
        order=list(record["order"]),
        allow_fallbacks=record.get("allow_fallbacks", False),
        quantizations=list(record.get("quantizations", [])),
        reasoning=record.get("reasoning"),
        price=(float(price[0]), float(price[1]), float(price[2])),
        max_tokens=record.get("max_tokens", DEFAULT_MAX_TOKENS))


def provider_object(config: dict[str, Any], slug: str) -> dict[str, Any]:
    spec = model(config, slug)
    out: dict[str, Any] = {
        "order": spec.order,
        "allow_fallbacks": spec.allow_fallbacks,
        "require_parameters": True,
        "data_collection": _table(config).get("data_collection", "deny"),
    }
    if _table(config).get("zdr"):
        out["zdr"] = True
    if spec.quantizations:
        out["quantizations"] = spec.quantizations
    return out


def api_key(config: dict[str, Any]) -> str:
    """Ключ из окружения. Ни значение, ни его часть в ошибку не попадают."""
    name = str(_table(config).get("key_env", DEFAULT_KEY_ENV))
    key = os.environ.get(name, "").strip()
    # Пробел или перевод строки внутри ключа http.client цитирует в тексте
    # своего исключения вместе с ключом — такой ключ не доходит до запроса.
    if not re.fullmatch(r'[^\s"\\]+', key) or not key.isascii():
        shown = name if re.fullmatch(r"[A-Z_][A-Z0-9_]*", name) else "key_env"
        msg = f"ключ OpenRouter не задан или испорчен: переменная {shown}"
        raise engines.EngineError(msg)
    return key


def cost(spec: ModelSpec, tokens_in: int, tokens_out: int,
         cache_read: int) -> float:
    """Цена в долларах. tokens_in — БЕЗ прочитанного из кэша, как у claude."""
    p_in, p_out, p_cache = spec.price
    return (tokens_in * p_in + tokens_out * p_out
            + cache_read * p_cache) / 1_000_000
