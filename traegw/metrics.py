"""Minimal Prometheus text-format metrics registry (counters, gauges, histograms)."""

from __future__ import annotations

import threading

DEFAULT_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)

_BS = chr(92)
_QUOTE = chr(34)
_LF = chr(10)


def _escape(value) -> str:
    return (
        str(value)
        .replace(_BS, _BS + _BS)
        .replace(_QUOTE, _BS + _QUOTE)
        .replace(_LF, _BS + "n")
    )


def _labels_key(labels) -> tuple:
    if not labels:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in dict(labels).items()))


def _fmt_labels(key: tuple, extra: tuple | None = None) -> str:
    pairs = list(key) + list(extra or ())
    if not pairs:
        return ""
    inner = ",".join(k + "=" + _QUOTE + _escape(v) + _QUOTE for k, v in pairs)
    return "{" + inner + "}"


def _num(value) -> str:
    value = float(value)
    if value.is_integer():
        return str(int(value))
    return repr(round(value, 6))


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._meta: dict[str, tuple[str, str]] = {}
        self._counters: dict[tuple, float] = {}
        self._hists: dict[tuple, dict] = {}

    def describe(self, name: str, help_text: str, kind: str = "counter") -> None:
        self._meta[name] = (help_text, kind)

    def inc(self, name: str, labels=None, amount: float = 1.0) -> None:
        key = (name, _labels_key(labels))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + float(amount)

    def observe(self, name: str, value: float, labels=None, buckets=None) -> None:
        key = (name, _labels_key(labels))
        bounds = tuple(buckets) if buckets else DEFAULT_BUCKETS
        with self._lock:
            entry = self._hists.get(key)
            if entry is None:
                entry = {"bounds": bounds, "counts": [0] * len(bounds), "sum": 0.0, "count": 0}
                self._hists[key] = entry
            entry["count"] += 1
            entry["sum"] += float(value)
            for i, bound in enumerate(entry["bounds"]):
                if value <= bound:
                    entry["counts"][i] += 1

    def render(self) -> str:
        with self._lock:
            counters = dict(self._counters)
            hists = dict(self._hists)
        names = sorted({n for n, _ in counters} | {n for n, _ in hists})
        lines: list[str] = []
        for name in names:
            help_text, kind = self._meta.get(name, (name, "counter"))
            lines.append("# HELP " + name + " " + help_text.replace(_LF, " "))
            lines.append("# TYPE " + name + " " + kind)
            if kind == "histogram":
                series = sorted((k, v) for k, v in hists.items() if k[0] == name)
                for (_, labels), entry in series:
                    for i, bound in enumerate(entry["bounds"]):
                        lines.append(
                            name + "_bucket" + _fmt_labels(labels, (("le", _num(bound)),)) + " " + str(entry["counts"][i])
                        )
                    lines.append(
                        name + "_bucket" + _fmt_labels(labels, (("le", "+Inf"),)) + " " + str(entry["count"])
                    )
                    lines.append(name + "_sum" + _fmt_labels(labels) + " " + _num(entry["sum"]))
                    lines.append(name + "_count" + _fmt_labels(labels) + " " + str(entry["count"]))
            else:
                series = sorted((k, v) for k, v in counters.items() if k[0] == name)
                for (_, labels), value in series:
                    lines.append(name + _fmt_labels(labels) + " " + _num(value))
        return _LF.join(lines) + _LF
