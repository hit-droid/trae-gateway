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


@dataclass
class AccountConfig:
    """One Trae account (an access token + optional device identity)."""

    name: str
    token: str
    realm: str = "cn"
    refresh_token: str = ""
    user_id: str = ""
    device_id: str = ""
    machine_id: str = ""


@dataclass
class GatewayConfig:
    host: str = "127.0.0.1"
    port: int = 8790
    api_keys: list[str] = field(default_factory=list)
    accounts: list[AccountConfig] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    upstream_hosts: list[str] = field(default_factory=list)
    request_timeout: float = 300.0
    max_attempts: int = 4
    cooldown_seconds: float = 60.0
    access_log: str = ""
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
        if not token:
            raise ValueError(f"accounts[{i}] ({name}) is missing token")
        realm = str(item.get("realm") or "cn").strip().lower()
        if realm not in REALMS:
            raise ValueError(f"accounts[{i}] ({name}) has unknown realm {realm!r}")
        accounts.append(
            AccountConfig(
                name=name,
                token=token,
                realm=realm,
                refresh_token=str(item.get("refresh_token") or ""),
                user_id=str(item.get("user_id") or item.get("userId") or ""),
                device_id=str(item.get("device_id") or ""),
                machine_id=str(item.get("machine_id") or ""),
            )
        )
    if len({a.name for a in accounts}) != len(accounts):
        raise ValueError("account names must be unique")
    return accounts


def _as_str_list(value: object, what: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ValueError(f"{what} must be a list of strings")
    return [v for v in value if v]


def load_config(path: str | None = None) -> GatewayConfig:
    """Load a TOML config file.

    When ``path`` is None, a single account is built from ``TRAEGW_TOKEN``
    (and optional ``TRAEGW_REALM``).
    """

    if path is None:
        token = os.environ.get("TRAEGW_TOKEN", "").strip()
        if not token:
            raise ValueError("no config path and TRAEGW_TOKEN is not set")
        cfg = GatewayConfig()
        cfg.accounts = [
            AccountConfig(
                name="env",
                token=token,
                realm=os.environ.get("TRAEGW_REALM", "cn").strip().lower() or "cn",
                user_id=os.environ.get("TRAEGW_USER_ID", ""),
                device_id=os.environ.get("TRAEGW_DEVICE_ID", ""),
            )
        ]
        cfg.api_keys = _as_str_list(
            os.environ.get("TRAEGW_API_KEYS", "").replace(",", " ").split() or None, "api_keys"
        )
        cfg.models = _as_str_list(
            os.environ.get("TRAEGW_MODELS", "").replace(",", " ").split() or None, "models"
        )
        return cfg

    with open(path, "rb") as fh:
        raw = tomllib.load(fh)

    server = raw.get("server") or {}
    upstream = raw.get("upstream") or {}

    raw_port = server.get("port")
    cfg = GatewayConfig(
        host=str(server.get("host") or "127.0.0.1"),
        port=8790 if raw_port is None else int(raw_port),
        api_keys=_as_str_list(server.get("api_keys"), "server.api_keys"),
        models=_as_str_list(server.get("models"), "server.models"),
        upstream_hosts=_as_str_list(upstream.get("hosts"), "upstream.hosts"),
        request_timeout=float(server.get("request_timeout") or 300.0),
        max_attempts=int(server.get("max_attempts") or 4),
        cooldown_seconds=float(server.get("cooldown") or 60.0),
        access_log=str(server.get("access_log") or ""),
    )
    cfg.accounts = _accounts_from(raw.get("accounts"))
    if not cfg.accounts:
        token = os.environ.get("TRAEGW_TOKEN", "").strip()
        if token:
            cfg.accounts = [AccountConfig(name="env", token=token, realm=os.environ.get("TRAEGW_REALM", "cn") or "cn")]
    if not cfg.accounts:
        raise ValueError("no accounts configured (add [[accounts]] with token, or set TRAEGW_TOKEN)")
    cfg.source_path = path
    return cfg


def hosts_for(account: AccountConfig, cfg: GatewayConfig) -> list[str]:
    """Chat hosts to use for an account: explicit override wins."""
    if cfg.upstream_hosts:
        return list(cfg.upstream_hosts)
    return list(REALM_HOSTS.get(account.realm, REALM_HOSTS["cn"]))
