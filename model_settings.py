"""Non-secret model profiles, registry migration and atomic persistence."""
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROLES = (('controller', '主控'), ('requirements', '需求'), ('developer', '开发'),
         ('tester', '测试'), ('reviewer', '审查'))
_MODEL_FIELDS = frozenset({'provider', 'model', 'base_url', 'api_key_env'})
_PROFILE_FIELDS = _MODEL_FIELDS | {'id', 'name'}
_REGISTRY_FIELDS = {'schema_version', 'active_model', 'models', 'roles'}
_SECRET = re.compile(r'(?i)(?:\b(?:sk|pk)[-_][A-Za-z0-9_-]{6,}|\bAIza[A-Za-z0-9_-]{12,}|'
                     r'\bBearer\s+\S+|(?:api[_-]?key|token|password|secret)\s*[:=]\s*\S+)')


def atomic_json(path: Path, value: dict):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _safe_text(value):
    """Reject controls and recognizable credentials without echoing rejected input."""
    return (not any(ord(c) < 32 or ord(c) == 127 for c in value)
            and _SECRET.search(value) is None)


def _reject_secret_values(strings, env_names):
    from runtime_support import _secret_values
    secrets = _secret_values()
    secrets.update(os.environ[name] for name in env_names
                   if isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name)
                   and os.environ.get(name))
    if any(secret == text or (len(secret) >= 4 and secret in text)
           for text in strings for secret in secrets):
        raise ValueError("模型配置只能保存环境变量名，禁止保存密钥值")


def _validate_settings(value, *, allow_empty=False):
    from model_client import normalize_provider
    if (not isinstance(value, dict) or set(value) != _MODEL_FIELDS
            or any(not isinstance(v, str) or not _safe_text(v) for v in value.values())):
        raise ValueError("需要 provider/model/base_url/api_key_env 四个文本字段；禁止保存密钥")
    result = {k: v.strip() for k, v in value.items()}
    try:
        result["provider"] = normalize_provider(result["provider"])
    except ValueError:
        raise ValueError("模型提供商无效") from None
    if (not result["model"] and not allow_empty) or len(result["model"]) > 200:
        raise ValueError("模型名称无效")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", result["api_key_env"]):
        raise ValueError("api_key_env 只能是环境变量名，不能填写密钥")
    url = result["base_url"]
    if url:
        try:
            parsed = urlsplit(url)
            decoded = unquote(url)
            if (len(url) > 2048 or parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None or parsed.query
                    or parsed.fragment or any(c in decoded for c in "\\?#@")
                    or any(c.isspace() for c in decoded) or not _safe_text(decoded)):
                raise ValueError
            parsed.port
        except ValueError:
            raise ValueError("接口地址必须为无凭据、查询或片段的 HTTP(S) URL") from None
    elif result["provider"] == "openai-compatible" and (result["model"] or not allow_empty):
        raise ValueError("兼容接口必须填写 base_url")
    _reject_secret_values(result.values(), [result["api_key_env"]])
    return result


def validate_model(value):
    """Validate the legacy four-field, configured model contract."""
    return _validate_settings(value)


def validate_models(value):
    """Return a normalized schema-v2 copy; unconfigured non-active slots are valid."""
    if not isinstance(value, dict) or set(value) != _REGISTRY_FIELDS:
        raise ValueError("模型注册表字段无效；禁止额外字段或密钥")
    if type(value["schema_version"]) is not int or value["schema_version"] != 2:
        raise ValueError("模型注册表 schema_version 必须为 2")
    models = value["models"]
    if not isinstance(models, list) or not 1 <= len(models) <= 100:
        raise ValueError("模型槽数量必须为 1..100")
    profiles, ids, names = [], set(), set()
    for profile in models:
        if not isinstance(profile, dict) or set(profile) != _PROFILE_FIELDS:
            raise ValueError("模型槽需要 id/name 和四个配置字段；禁止额外字段或密钥")
        model_id, name = profile["id"], profile["name"]
        if not isinstance(model_id, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", model_id):
            raise ValueError("模型 ID 无效")
        if not isinstance(name, str) or not _safe_text(name) or not 1 <= len(name.strip()) <= 100:
            raise ValueError("模型显示名称无效")
        if not _safe_text(model_id) or model_id in ids or name.strip().casefold() in names:
            raise ValueError("模型 ID 或显示名称重复或无效")
        settings = _validate_settings({k: profile[k] for k in _MODEL_FIELDS}, allow_empty=True)
        profiles.append(dict(id=model_id, name=name.strip(), **settings))
        ids.add(model_id)
        names.add(name.strip().casefold())
    active = value["active_model"]
    if not isinstance(active, str) or active not in ids:
        raise ValueError("active_model 必须引用存在的模型 ID")
    if not next(profile for profile in profiles if profile["id"] == active)["model"]:
        raise ValueError("active_model 必须已配置模型")
    roles = value["roles"]
    if (not isinstance(roles, dict) or set(roles) != {role for role, _ in ROLES}
            or any(not isinstance(model_id, str) or model_id not in ids for model_id in roles.values())):
        raise ValueError("五个角色必须各自引用存在的模型 ID")
    _reject_secret_values((text for profile in profiles for text in profile.values()),
                          [profile["api_key_env"] for profile in profiles])
    return dict(schema_version=2, active_model=active, models=profiles, roles=dict(roles))


def default_models(settings):
    """Migrate one configured model into eight reserved profiles, without writing."""
    first = dict(id="model-1", name="模型 1", **validate_model(settings))
    models = [first] + [dict(id=f"model-{i}", name=f"模型 {i}", provider="deepseek", model="",
                             base_url="", api_key_env=f"MODEL_{i}_API_KEY") for i in range(2, 9)]
    return validate_models(dict(schema_version=2, active_model="model-1", models=models,
                                roles={role: "model-1" for role, _ in ROLES}))


def model_settings_for(registry, model_id):
    """Return a fresh four-field configuration, including an empty reserved slot."""
    validated = validate_models(registry)
    profile = next((profile for profile in validated["models"] if profile["id"] == model_id), None)
    if profile is None:
        raise ValueError("模型 ID 不存在")
    return {k: profile[k] for k in _MODEL_FIELDS}


def active_settings(registry):
    return model_settings_for(registry, registry.get("active_model") if isinstance(registry, dict) else None)


def load_models(path):
    """Load v2 or migrate legacy settings in memory; never rewrite on read."""
    path = Path(path)
    if path.exists():
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError):
            raise ValueError("模型配置不是有效 JSON") from None
        return validate_models(value) if isinstance(value, dict) and "schema_version" in value else default_models(value)
    import config
    return default_models(dict(provider=config.AGENT_PROVIDER, model=config.AGENT_MODEL,
                               base_url=config.AGENT_BASE_URL or "", api_key_env=config.AGENT_API_KEY_ENV))


def load_model(path):
    return active_settings(load_models(path))
