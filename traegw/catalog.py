"""Model catalog discovery through Trae's ``get_detail_param`` endpoint."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

from .config import AccountConfig, GatewayConfig, hosts_for
from .protocol import build_headers

DETAIL_PATH = "/api/ide/v1/get_detail_param"
CATALOG_FUNCTIONS = ("solo_work_lite", "chat_v3")


class CatalogError(Exception):
    pass


def _looks_like_model(item: dict) -> bool:
    return bool(str(item.get("config_name") or item.get("configName") or "").strip())


def _extract_models(obj, found: list[dict], seen: set[str]) -> None:
    """Recursively collect model descriptors from an unknown JSON shape."""
    if isinstance(obj, list):
        for item in obj:
            _extract_models(item, found, seen)
        return
    if not isinstance(obj, dict):
        return
    if _looks_like_model(obj):
        name = str(obj.get("config_name") or obj.get("configName")).strip()
        if name and name not in seen:
            seen.add(name)
            raw_name = obj.get("model_name") or obj.get("modelName") or name
            display = obj.get("display_name") or obj.get("displayName")
            if isinstance(display, dict):
                display = display.get("display_name") or display.get("name") or name
            found.append(
                {
                    "id": name,
                    "object": "model",
                    "created": 0,
                    "owned_by": "trae",
                    "display_name": str(display or name),
                    "upstream_model": str(raw_name),
                    "function": str(obj.get("function") or obj.get("raw_chat_function") or ""),
                    "multimodal": bool(obj.get("multimodal")),
                    "toolcall_compatible": obj.get("toolcall_compatible", obj.get("toolcallCompatible")),
                }
            )
    for value in obj.values():
        if isinstance(value, (dict, list)):
            _extract_models(value, found, seen)


def parse_catalog(payload, function: str = "") -> list[dict]:
    found: list[dict] = []
    _extract_models(payload, found, set())
    for model in found:
        if function and not model.get("function"):
            model["function"] = function
    return found


def fetch_catalog(
    account: AccountConfig,
    cfg: GatewayConfig,
    function: str | None = None,
    *,
    timeout: float = 20.0,
) -> list[dict]:
    """Fetch the model catalog for one account (JSON, with SSE fallback)."""
    fn = str(function or cfg.catalog_function or "solo_work_lite")
    body = {
        "function": fn,
        "config_names": None,
        "need_prompt": False,
        "current_config_info": None,
        "poly_prompt": True,
        "mode_type": None,
        "agent_type": None,
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = build_headers(account)
    headers["Accept"] = "application/json"
    last_exc: Exception | None = None
    for host in hosts_for(account, cfg):
        url = host.rstrip("/") + DETAIL_PATH
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                text = ""
            raise CatalogError("catalog HTTP " + str(exc.code) + ": " + text)
        except Exception as exc:
            last_exc = exc
            continue
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            # Some deployments answer SSE even for catalog calls.
            payload = None
            try:
                from .protocol import iter_sse

                text = raw.decode("utf-8", "replace")
                for event, event_data in iter_sse(text.splitlines()):
                    if isinstance(event_data, dict) and event_data:
                        payload = event_data
            except Exception:
                payload = None
            if payload is None:
                raise CatalogError("catalog returned invalid JSON")
        if isinstance(payload, dict):
            code = payload.get("code")
            if code not in (None, 0, "0") and not payload.get("data") and not payload.get("Result"):
                raise CatalogError("catalog error: " + str(payload.get("message") or payload.get("msg") or code))
        return parse_catalog(payload, fn)
    raise CatalogError("catalog unreachable: " + (str(last_exc) if last_exc else "no upstream host"))


class ModelCatalog:
    """TTL cache of discovered models, shared by ``/v1/models`` and admin."""

    def __init__(self, cfg: GatewayConfig):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._models: list[dict] = []
        self._fetched_at = 0.0
        self._function = cfg.catalog_function
        self._last_error = ""
        self._source = ""

    def _stale(self) -> bool:
        ttl = float(self.cfg.catalog_ttl)
        if ttl <= 0:
            return True
        return (time.time() - self._fetched_at) >= ttl

    def refresh(self, pool, function: str | None = None) -> dict:
        """Fetch the catalog using healthy accounts in pool order."""
        fn = str(function or self.cfg.catalog_function or "solo_work_lite")
        errors: list[str] = []
        for state in pool.candidates():
            try:
                models = fetch_catalog(state.account, self.cfg, fn, timeout=min(20.0, self.cfg.request_timeout))
            except Exception as exc:
                errors.append(state.account.name + ": " + str(exc)[:200])
                continue
            with self._lock:
                self._models = models
                self._fetched_at = time.time()
                self._function = fn
                self._last_error = ""
                self._source = state.account.name
            return {"ok": True, "function": fn, "count": len(models), "source": state.account.name}
        message = "; ".join(errors) or "no accounts"
        with self._lock:
            self._last_error = message[:500]
        raise CatalogError(message[:500])

    def ensure(self, pool) -> None:
        """Best-effort refresh when discovery is enabled and cache is stale."""
        if not self.cfg.model_discovery:
            return
        if not self._stale():
            return
        try:
            self.refresh(pool)
        except CatalogError:
            pass

    def list_models(self, pool) -> list[dict]:
        self.ensure(pool)
        with self._lock:
            discovered = [dict(item) for item in self._models]
        configured = [
            {"id": name, "object": "model", "created": 0, "owned_by": "trae", "source": "config"}
            for name in self.cfg.models
        ]
        seen = {item["id"] for item in configured}
        for item in discovered:
            item.setdefault("source", "catalog")
            if item["id"] not in seen:
                configured.append(item)
                seen.add(item["id"])
        return configured

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "enabled": bool(self.cfg.model_discovery),
                "function": self._function,
                "count": len(self._models),
                "fetched_at": self._fetched_at,
                "stale": self._stale() if self._fetched_at else True,
                "source": self._source,
                "last_error": self._last_error,
                "models": [dict(item) for item in self._models],
            }
