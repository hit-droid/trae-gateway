"""Configuration for trae-gateway (TOML, stdlib tomllib)."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field

REALMS = ("cn", "intl")

# Default Trae hosts per realm (chat data plane).
REALM_HOSTS = {
    "cn": ["https://trae-api-cn.mchost.guru"],
    "intl": [
        "https://core-normal.traeapi.us",
        "https://core-normal.trae.ai",
        "https://coresg-normal.trae.ai",
    ],
}

LOAD_BALANCERS = ("round-robin", "least-inflight", "least-failures", "random")
_LOAD_BALANCE_ALIASES = {
    "rr": "round-robin",
    "round_robin": "round-robin",
    "roundrobin": "round-robin",
    "least_inflight": "least-inflight",
    "least-in-flight": "least-inflight",
    "least-connections": "least-inflight",
    "least_connections": "least-inflight",
    "least-errors": "least-failures",
    "least_errors": "least-failures",
    "least-failure": "least-failures",
}


def normalize_load_balancer(value: object) -> str:
    text = str(value or "round-robin").strip().lower()
    text = _LOAD_BALANCE_ALIASES.get(text, text)
    if text not in LOAD_BALANCERS:
        raise ValueError("unknown load_balancer %r (expected one of %s)" % (value, ", ".join(LOAD_BALANCERS)))
    return text


@dataclass
class AccountConfig:
    """One Trae account (an access token + optional refresh/device identity)."""

    name: str
    token: str
    realm: str = "cn"
    refresh_token: str = ""
    user_id: str = ""
    device_id: str = ""
    machine_id: str = ""
    expires_at: float = 0.0
    refresh_expires_at: float = 0.0


@dataclass
class GatewayConfig:
    host: str = "127.0.0.1"
    port: int = 8790
    api_keys: list[str] = field(default_factory=list)
    accounts: list[AccountConfig] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    upstream_hosts: list[str] = field(default_factory=list)
    auth_hosts: list[str] = field(default_factory=list)
    request_timeout: float = 300.0
    max_attempts: int = 4
    cooldown_seconds: float = 60.0
    access_log: str = ""
    # load balancing / limits
    load_balancer: str = "round-robin"
    rate_limit_rpm: int = 0
    rate_limit_tpm: int = 0
    # model catalog discovery
    model_discovery: bool = False
    catalog_function: str = "solo_work_lite"
    catalog_ttl: float = 300.0
    # persistence
    stats_file: str = ""
    state_file: str = ""
    # token refresh
    auto_refresh: bool = True
    refresh_skew: float = 120.0
    source_path: str | None = None


def _accounts_from(raw: object) -> list[AccountConfig]:
    accounts: list[AccountConfig] = []
    if not isinstance(raw, list):
        raise ValueError("accounts must be a list of tables ([[accounts]])")
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"accounts[{i}] is not a table")
        name = str(item.get("name") or f"account{i + 1}").strip()
        token = str(item.get("token") or "").strip()
        refresh_token = str(item.get("refresh_token") or item.get("refreshToken") or "").strip()
        if not token and not refresh_token:
            raise ValueError(f"accounts[{i}] ({name}) is missing token")
        realm = str(item.get("realm") or "cn").strip().lower()
        if realm not in REALMS:
            raise ValueError(f"accounts[{i}] ({name}) has unknown realm {realm!r}")
        try:
            expires_at = float(item.get("expires_at") or item.get("expiresAt") or 0.0)
            refresh_expires_at = float(item.get("refresh_expires_at") or 0.0)
        except (TypeError, ValueError):
            raise ValueError(f"accounts[{i}] ({name}) has invalid expires_at")
        accounts.append(
            AccountConfig(
                name=name,
                token=token,
                realm=realm,
                refresh_token=refresh_token,
                user_id=str(item.get("user_id") or item.get("userId") or ""),
                device_id=str(item.get("device_id") or ""),
                machine_id=str(item.get("machine_id") or ""),
                expires_at=expires_at,
                refresh_expires_at=refresh_expires_at,
            )
        )
    if len({a.name for a in accounts}) != len(accounts):
        raise ValueError("account names must be unique")
    return accounts


def _as_str_list(value: object, what: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = value.replace(",", " ").split()
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ValueError(f"{what} must be a list of strings")
    return [v for v in value if v]


def _int_value(value: object, default: int = 0) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return int(value)
    return max(0, int(value))


def _float_value(value: object, default: float) -> float:
    if value is None or value == "":
        return default
    return float(value)


def _bool_value(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def load_config(path: str | None = None) -> GatewayConfig:
    """Load a TOML config file.

    When ``path`` is None, a single account is built from ``TRAEGW_TOKEN``
    (and optional ``TRAEGW_REALM`` / ``TRAEGW_REFRESH_TOKEN``).
    """

    if path is None:
        token = os.environ.get("TRAEGW_TOKEN", "").strip()
        refresh_token = os.environ.get("TRAEGW_REFRESH_TOKEN", "").strip()
        if not token and not refresh_token:
            raise ValueError("no config path and TRAEGW_TOKEN is not set")
        cfg = GatewayConfig()
        cfg.accounts = [
            AccountConfig(
                name="env",
                token=token,
                realm=os.environ.get("TRAEGW_REALM", "cn").strip().lower() or "cn",
                refresh_token=refresh_token,
                user_id=os.environ.get("TRAEGW_USER_ID", ""),
                device_id=os.environ.get("TRAEGW_DEVICE_ID", ""),
            )
        ]
        cfg.api_keys = _as_str_list(os.environ.get("TRAEGW_API_KEYS", ""), "api_keys")
        cfg.models = _as_str_list(os.environ.get("TRAEGW_MODELS", ""), "models")
        cfg.load_balancer = normalize_load_balancer(os.environ.get("TRAEGW_LOAD_BALANCER"))
        cfg.rate_limit_rpm = _int_value(os.environ.get("TRAEGW_RATE_LIMIT_RPM"), 0)
        cfg.rate_limit_tpm = _int_value(os.environ.get("TRAEGW_RATE_LIMIT_TPM"), 0)
        cfg.model_discovery = _bool_value(os.environ.get("TRAEGW_MODEL_DISCOVERY"), False)
        cfg.catalog_function = os.environ.get("TRAEGW_CATALOG_FUNCTION", "solo_work_lite")
        cfg.stats_file = os.environ.get("TRAEGW_STATS_FILE", "")
        cfg.state_file = os.environ.get("TRAEGW_STATE_FILE", "")
        cfg.access_log = os.environ.get("TRAEGW_ACCESS_LOG", "")
        cfg.auth_hosts = _as_str_list(os.environ.get("TRAEGW_AUTH_HOSTS", ""), "auth_hosts")
        return cfg

    with open(path, "rb") as fh:
        raw = tomllib.load(fh)

    if not isinstance(raw, dict):
        raise ValueError("config root must be a TOML table")
    server = raw.get("server") or {}
    upstream = raw.get("upstream") or {}
    if not isinstance(server, dict) or not isinstance(upstream, dict):
        raise ValueError("[server] and [upstream] must be tables")
    limits = server.get("rate_limit") if isinstance(server.get("rate_limit"), dict) else {}
    catalog = server.get("catalog") if isinstance(server.get("catalog"), dict) else {}

    raw_port = server.get("port")
    cfg = GatewayConfig(
        host=str(server.get("host") or "127.0.0.1"),
        port=8790 if raw_port is None else int(raw_port),
        api_keys=_as_str_list(server.get("api_keys"), "server.api_keys"),
        models=_as_str_list(server.get("models"), "server.models"),
        upstream_hosts=_as_str_list(upstream.get("hosts"), "upstream.hosts"),
        auth_hosts=_as_str_list(upstream.get("auth_hosts"), "upstream.auth_hosts"),
        request_timeout=_float_value(server.get("request_timeout"), 300.0),
        max_attempts=max(1, _int_value(server.get("max_attempts"), 4)),
        cooldown_seconds=_float_value(server.get("cooldown"), 60.0),
        access_log=str(server.get("access_log") or ""),
        load_balancer=normalize_load_balancer(server.get("load_balancer")),
        rate_limit_rpm=_int_value(server.get("rate_limit_rpm", limits.get("rpm")), 0),
        rate_limit_tpm=_int_value(server.get("rate_limit_tpm", limits.get("tpm")), 0),
        model_discovery=_bool_value(server.get("model_discovery", catalog.get("enabled")), False),
        catalog_function=str(server.get("catalog_function") or catalog.get("function") or "solo_work_lite"),
        catalog_ttl=max(0.0, _float_value(server.get("catalog_ttl", catalog.get("ttl")), 300.0)),
        stats_file=str(server.get("stats_file") or ""),
        state_file=str(server.get("state_file") or ""),
        auto_refresh=_bool_value(server.get("auto_refresh"), True),
        refresh_skew=max(0.0, _float_value(server.get("refresh_skew"), 120.0)),
    )
    cfg.accounts = _accounts_from(raw.get("accounts") or [])
    if not cfg.accounts:
        token = os.environ.get("TRAEGW_TOKEN", "").strip()
        refresh_token = os.environ.get("TRAEGW_REFRESH_TOKEN", "").strip()
        if token or refresh_token:
            cfg.accounts = [
                AccountConfig(
                    name="env",
                    token=token,
                    realm=os.environ.get("TRAEGW_REALM", "cn").strip().lower() or "cn",
                    refresh_token=refresh_token,
                    user_id=os.environ.get("TRAEGW_USER_ID", ""),
                )
            ]
    if not cfg.accounts:
        raise ValueError("no accounts configured (add [[accounts]] with token, or set TRAEGW_TOKEN)")
    cfg.source_path = path
    return cfg


def hosts_for(account: AccountConfig, cfg: GatewayConfig) -> list[str]:
    """Chat hosts to use for an account: explicit override wins."""
    if cfg.upstream_hosts:
        return list(cfg.upstream_hosts)
    return list(REALM_HOSTS.get(account.realm, REALM_HOSTS["cn"]))


def auth_hosts_for(realm: str) -> list[str]:
    """OAuth/OIDC hosts used by ExchangeToken, per realm."""
    if realm == "intl":
        return [
            "https://grow-normal.trae.ai",
            "https://grow-normal.traeapi.us",
            "https://growsg-normal.trae.ai",
        ]
    return ["https://api.trae.com.cn", "https://api.trae.cn"]
