"""Per-operation scheduling for OpenAI-compatible local inference servers."""
from dataclasses import dataclass, field
from threading import Condition
from time import monotonic
from urllib.parse import urlsplit

import httpx
from openai import APIConnectionError, APIError

from Backend.infrastructure.llm.auto_concurrency import MAX_AUTO_CONCURRENCY


def validate_nodes(platform, normalize):
    rows = platform.get("nodes", [])
    if (not isinstance(rows, list) or platform.get("node_mode", "auto") not in ("auto", "round", "weighted")
            or type(platform.get("multi_node", False)) is not bool):
        raise ValueError("多节点配置格式错误")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or type(row.get("enabled", True)) is not bool
                or any(not isinstance(row.get(k, ""), str) for k in ("url", "name", "model", "api_key"))):
            raise ValueError("节点配置格式错误")
        url = row.get("url", "")
        try:
            parts = urlsplit(url)
            if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                    or "?" in url or "#" in url or parts.port == 0 or "\\" in url
                    or any(c.isspace() or not c.isprintable() for c in url)):
                raise ValueError
            endpoint = httpx.URL(normalize(url))
        except (ValueError, httpx.InvalidURL):
            raise ValueError("节点地址无效") from None
        if endpoint in seen:
            raise ValueError("多节点地址重复")
        seen.add(endpoint)
        if any(not 33 <= ord(c) <= 126 for c in row.get("api_key", "")):
            raise ValueError("节点密钥格式无效")
        for name, default, maximum in (("limit", 0, 1024), ("weight", 1, 100)):
            value = row.get(name, default)
            if type(value) is not int or not default <= value <= maximum:
                raise ValueError("节点并发或权重无效")
        for name, maximum in (("temperature", 2), ("top_p", 1)):
            value = row.get(name)
            if value is not None and (type(value) not in (float, int) or not 0 <= value <= maximum):
                raise ValueError("节点采样参数无效")


def test_node(platform, index, normalize):
    rows = platform.get("nodes", [])
    if not isinstance(rows, list) or not 0 <= index < len(rows):
        raise ValueError("节点不存在")
    row = rows[index]
    # An invalid legacy entry should not block testing a different endpoint.
    validate_nodes({"nodes": [row]}, normalize)
    model = row.get("model") or platform.get("model")
    if not model:
        raise ValueError("未设置模型")
    try:
        response = httpx.post(normalize(row["url"]) + "/chat/completions",
                              headers={"Authorization": "Bearer " + (row.get("api_key") or "no_key_required")},
                              json={"model": model, "messages": [{"role": "user", "content": "Hello"}],
                                    "max_tokens": 8}, timeout=15, trust_env=False)
        response.raise_for_status().json()["choices"][0]["message"]
        return "连接成功"
    except httpx.HTTPStatusError as exc:
        return f"HTTP {exc.response.status_code}"
    except (httpx.HTTPError, ValueError, IndexError, KeyError, TypeError):
        return "测试失败"


def slots(url, key):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        response = httpx.get(url.removesuffix("/v1") + "/slots", headers=headers,
                             timeout=2, trust_env=False)
        data = response.raise_for_status().json()
        if isinstance(data, list) and data and all(isinstance(x, dict) for x in data):
            return min(len(data), MAX_AUTO_CONCURRENCY)
    except (httpx.HTTPError, ValueError):
        pass
    return 0


@dataclass(eq=False)
class Node:
    params: dict = field(repr=False)
    limit: int
    weight: int
    adaptive: bool
    name: str = ""
    output_tokens: int = 0
    active: int = 0
    credit: int = 0
    latency: float = 0
    retry_at: float = 0
    failures: int = 0
    successes: int = 0
    invalid: bool = False


class NodePool:
    def __init__(self, platform, normalize, log, rpm, limits=None):
        validate_nodes(platform, normalize)
        self.nodes = []
        self.mode = platform.get("node_mode", "auto")
        self.log = log
        self.lock = Condition()
        self.paused = False
        self.interval = 60 / rpm
        self.next_start = 0
        self.first_start = None
        for index, row in enumerate(platform.get("nodes", []), 1):
            if not row.get("enabled", True):
                continue
            url = normalize(row["url"])
            key = row.get("api_key", "")
            model = row.get("model") or platform.get("model")
            if not isinstance(model, str) or not model.strip():
                raise ValueError("节点未指定模型且接口默认模型为空")
            limit, weight = row.get("limit", 0), row.get("weight", 1)
            if not limit:
                limit = limits[url] if limits and url in limits else slots(url, key)
            params = dict(api_url=url, api_key=key or "no_key_required",
                          model_name=model.strip(), extra_headers={})
            for name in ("temperature", "top_p"):
                if row.get(name) is not None:
                    params[name] = row[name]
            name = row.get("name", "").strip() or f"节点 {index}"
            self.nodes.append(Node(params, limit or 1, weight, not limit, name=name))
            if limits is None:
                log(f"节点 {url} 并发：{limit or '自动（1 至 4）'}")
        if not self.nodes:
            raise ValueError("多节点模式至少需要一个已启用的节点")
        self.capacity = sum(4 if n.adaptive else n.limit for n in self.nodes)
        self.limits = {n.params["api_url"]: 0 if n.adaptive else n.limit for n in self.nodes}

    def speeds(self):
        # A shared wall clock measures each node's contribution even when
        # multiple slots overlap. Never forward provider settings to the UI.
        with self.lock:
            elapsed = monotonic() - self.first_start if self.first_start is not None else 0
            return [{"name": n.name, "tps": n.output_tokens / elapsed if elapsed > 0 and n.output_tokens else None}
                    for n in self.nodes]

    def _choose(self, ready):
        if self.mode in ("round", "weighted"):
            def score(node):
                return node.credit + (node.weight if self.mode == "weighted" else 1)
            selected = max(ready, key=score)
            if selected.active >= selected.limit:
                return None
            total = 0
            for node in ready:
                weight = node.weight if self.mode == "weighted" else 1
                node.credit += weight
                total += weight
            selected.credit -= total
            return selected
        # Give unmeasured servers a turn, then favour free slots and short service time.
        return min(ready, key=lambda n: (not n.failures, n.active / n.limit, n.latency))

    def _acquire(self, excluded, cancelled):
        waiting_since = monotonic()
        with self.lock:
            while not cancelled():
                now = monotonic()
                candidates = [n for n in self.nodes if n not in excluded and not n.invalid]
                if not candidates:
                    return None
                strict = self.mode in ("round", "weighted") and now - waiting_since < 2
                ready = [n for n in candidates if (strict or n.active < n.limit) and
                         (not n.failures or (not n.active and now >= n.retry_at))]
                if ready and now >= self.next_start:
                    node = self._choose(ready)
                    if node is None:
                        self.lock.wait(.25)
                        continue
                    self.next_start = now + self.interval
                    if self.first_start is None:
                        self.first_start = now
                    node.active += 1
                    return node
                if not self.paused and all(n.failures or n.invalid for n in self.nodes):
                    self.paused = True
                    self.log("所有节点暂不可用，保留进度并等待重连，可停止任务。")
                self.lock.wait(min(.25, self.next_start - now) if ready else .25)

    def request(self, config, dispatch):
        cancelled = config.get("is_cancelled") or (lambda: False)
        excluded = set()
        while (node := self._acquire(excluded, cancelled)) is not None:
            started = monotonic()
            transient = success = invalid = False
            try:
                result = dispatch({**config, **node.params, "_node_attempt": True})
                success = not result[0]
                if success or cancelled():
                    return result
                excluded.add(node)
            except APIError as exc:
                status = getattr(exc, "status_code", None)
                invalid = status in (401, 403, 404)
                transient = isinstance(exc, APIConnectionError) or status in (408, 429, 500, 502, 503, 504)
                # Only cancellable jobs may wait indefinitely for recovery.
                if not transient or not config.get("is_cancelled"):
                    excluded.add(node)
                self.log(f"节点 {node.params['api_url']} 请求失败：{status or type(exc).__name__}")
            finally:
                with self.lock:
                    node.active -= 1
                    if success and isinstance(result[4], int) and result[4] > 0:
                        node.output_tokens += result[4]
                    if invalid:
                        node.invalid = True
                    elif transient and node.retry_at <= started:
                        node.failures += 1
                        node.retry_at = monotonic() + min(30, 2 ** min(node.failures, 5))
                        node.successes = 0
                        if node.adaptive:
                            node.limit = 1
                    elif success and started >= node.retry_at:
                        elapsed = monotonic() - started
                        node.latency = .8 * node.latency + .2 * elapsed if node.latency else elapsed
                        node.successes += 1
                        if node.adaptive and node.successes >= 4 * node.limit:
                            node.limit = min(4, node.limit + 1)
                            node.successes = 0
                        if self.paused or node.failures:
                            self.log(f"节点 {node.params['api_url']} 已恢复")
                        self.paused = False
                        node.failures = 0
                    elif node in excluded:
                        node.latency = max(node.latency, 60)
                    self.lock.notify_all()
        return True, None, None, None, None
