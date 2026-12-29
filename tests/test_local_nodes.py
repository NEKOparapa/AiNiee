import json
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from Backend.application.execution_context import ExecutionContext
from Backend.application.translation_service import translate_model
from Backend.domain.config.task_config import TaskConfig
from Backend.infrastructure.config.store import ConfigStore
from Backend.infrastructure.llm.llm_requester import LLMRequester


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, status, value):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(value).encode())

    def do_GET(self):
        if self.path == "/slots":
            self.server.probes += 1
            self.send(200, [{}] * self.server.capacity)
        else:
            self.send(404, {})

    def do_POST(self):
        server = self.server
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with server.lock:
            server.calls.append((self.headers["Authorization"], data))
            server.active += 1
            server.peak = max(server.peak, server.active)
        time.sleep(server.delay)
        with server.lock:
            server.active -= 1
        if server.status != 200:
            self.send(server.status, {"error": {"message": "offline"}})
            return
        self.send(200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": "1.译文"}}]})


class LocalNodes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.servers = []
        for i in range(2):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.lock = threading.Lock()
            cls.servers.append(server)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.addClassCleanup(server.server_close)
            cls.addClassCleanup(server.shutdown)

    def setUp(self):
        self.nodes = []
        self.stop = threading.Event()
        for i, s in enumerate(self.servers):
            s.probes = 0
            s.calls, s.active, s.peak, s.status, s.capacity, s.delay = [], 0, 0, 200, i+1, .02
            self.nodes.append(dict(url=f"http://127.0.0.1:{s.server_port}", model=f"q{i}",
                                   api_key=f"demo{i}", weight=3 if i == 0 else 1))

    def test_snapshot(self):
        from Backend.application.translation_service import resolve_translation_config
        cfg = self.config()
        other = resolve_translation_config(cfg)
        self.assertIsNot(cfg._node_pool, other._node_pool)
        self.assertEqual(other.worker_thread_counts, 3)
        self.assertEqual([s.probes for s in self.servers], [1, 1])

    def test_node_probe(self):
        from Backend.infrastructure.llm.node_pool import test_node
        cfg = self.config()
        cfg.platforms["sakura"]["nodes"].append({"enabled": False, "url": "bad"})
        self.assertEqual(test_node(cfg.platforms["sakura"], 1, lambda url: url + "/v1"), "连接成功")
        self.assertEqual(self.servers[1].calls[0][0], "Bearer demo1")

    def test_pool_ignores_single_endpoint_key_count(self):
        cfg = self.config(api_key="one,two", rpm_limit=60)
        self.assertEqual(cfg.rpm_limit, 60)
        self.assertEqual(cfg._node_pool.interval, 1)
        single = self.config(api_key="one,two", rpm_limit=60, multi_node=False, user_thread_counts=1)
        self.assertEqual(single.rpm_limit, 120)

    def test_without_cancellation_tries_each_unavailable_node_once(self):
        for server in self.servers:
            server.status = 503
        params = self.config().get_active_platform_configuration()
        result = LLMRequester().sent_request([{"role": "user", "content": "Hi"}], "Test", params)
        self.assertTrue(result[0])
        self.assertEqual([len(server.calls) for server in self.servers], [1, 1])

    def test_adaptive(self):
        self.nodes[1]["enabled"] = False
        self.nodes[0].update(top_p=.6, temperature=.2)
        self.servers[0].capacity = 0
        cfg = self.config("LocalLLM")
        node = cfg._node_pool.nodes[0]
        self.assertEqual(node.limit, 1)
        for _ in range(24):
            self.assertFalse(self.call(cfg)[0])
        self.assertEqual(node.limit, 4)
        data = self.servers[0].calls[0][1]
        self.assertEqual((data["top_p"], data["temperature"]), (.6, .2))

    def test_invalid(self):
        for bad in (dict(url=""), dict(api_key="a\nb"), dict(top_p=2), dict(limit=-1), dict(model="")):
            with self.assertRaises(ValueError):
                self.config(nodes=[{**self.nodes[0], **bad}], model="")

    def isolated_config_path(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "config.json"
        self.enterContext(patch("Backend.infrastructure.config.store.migrate_config_if_needed"))
        self.enterContext(patch("Backend.infrastructure.config.store.config_path", return_value=path))
        self.enterContext(patch.object(ConfigStore, "CONFIG_PATH", None))
        return path

    def test_save_and_import_reject_invalid_or_equivalent_urls_before_writing(self):
        store = ConfigStore()
        path = self.isolated_config_path()
        backup = path.with_name("backup.json")
        valid = {"url": "http://LOCALHOST:80/v1/chat/completions"}
        store.save_config({"platforms": {"sakura": {"nodes": [valid]}}})
        before = path.read_bytes()
        for url in ("http://localhost/", "http://localhost/v1", r"http://host/\v1",
                    "http://host/\x00", "http://host:99999", "http://user@host"):
            nodes = [valid, {"url": url, "enabled": False}]
            profile = {"platforms": {"LocalLLM_2": {"nodes": nodes}}}
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    store.save_config(profile)
                backup.write_text(json.dumps(profile), encoding="utf8")
                with self.assertRaises(ValueError):
                    store.import_config(backup)
                self.assertEqual(path.read_bytes(), before)

    def test_legacy_bad_endpoint_can_be_repaired_after_startup(self):
        path = self.isolated_config_path()
        path.write_text(json.dumps({"platforms": {"sakura": {"nodes": [{"url": "bad"}]}}}), encoding="utf8")
        store = ConfigStore()
        cfg = store.initialize_config()
        cfg["platforms"]["sakura"]["nodes"] = self.nodes
        store.save_config(cfg)
        self.assertEqual(store.load_config()["platforms"]["sakura"]["nodes"], self.nodes)

    def test_bad_key_isolation(self):
        self.servers[0].status = 401
        cfg = self.config()
        for _ in range(3):
            self.assertFalse(self.call(cfg)[0])
        self.assertEqual([len(s.calls) for s in self.servers], [1, 3])

    def test_node_output_speed_uses_one_clock(self):
        self.nodes[0]["name"] = "RTX 4070"
        pool = self.config(node_mode="round")._node_pool
        self.assertEqual(pool.speeds(), [{"name": "RTX 4070", "tps": None}, {"name": "节点 2", "tps": None}])
        with patch("Backend.infrastructure.llm.node_pool.monotonic", return_value=10) as clock:
            pool.request({}, lambda _: (False, "", "a", 999, 100))
            clock.return_value = 11
            pool.request({}, lambda _: (False, "", "b", 999, 200))
            clock.return_value = 12
            pool.request({}, lambda _: (False, "", "c", 999, 50))
            clock.return_value = 15
            self.assertEqual(pool.speeds(), [{"name": "RTX 4070", "tps": 30}, {"name": "节点 2", "tps": 40}])

    def test_one_backoff_per_outage(self):
        import httpx
        from openai import APIConnectionError
        self.nodes[0]["limit"] = 4
        self.nodes[1]["enabled"] = False
        pool = self.config()._node_pool
        barrier = threading.Barrier(4, timeout=5)

        def fail(params):
            barrier.wait()
            self.stop.set()
            raise APIConnectionError(request=httpx.Request("POST", params["api_url"]))

        with ThreadPoolExecutor(4) as executor:
            futures = [executor.submit(pool.request, {"is_cancelled": self.stop.is_set}, fail) for _ in range(4)]
            for f in futures:
                self.assertTrue(f.result()[0])
        self.assertEqual((pool.nodes[0].failures, pool.nodes[0].active), (1, 0))

    def test_slow_round_fallback(self):
        pool = self.config(node_mode="round")._node_pool
        first = pool._acquire(set(), self.stop.is_set)
        self.assertIs(first, pool.nodes[0])
        self.assertIs(pool._acquire(set(), self.stop.is_set), pool.nodes[1])
        timer = threading.Timer(5, self.stop.set)
        timer.start()
        try:
            self.assertIs(pool._acquire(set(), self.stop.is_set), pool.nodes[1])
        finally:
            timer.cancel()

    def config(self, tag="sakura", **options):
        preset = json.loads(Path("Backend/resources/platforms/preset.json").read_text("utf8"))["platforms"][tag]
        preset.update(multi_node=True, nodes=self.nodes, rpm_limit=60000)
        preset.update(options)
        return TaskConfig.from_snapshot(dict(platforms={tag: preset}, api_settings={"active": tag}))

    def call(self, config):
        params = config.get_active_platform_configuration()
        params["is_cancelled"] = self.stop.is_set
        return LLMRequester().sent_request([{"role": "user", "content": "Hi"}], "Test", params)

    def test_weighted(self):
        self.nodes[0].update(top_p=.5, temperature=.22)
        cfg = self.config(node_mode="weighted")
        self.assertEqual(cfg.worker_thread_counts, 3)
        with ThreadPoolExecutor(3) as executor:
            self.assertTrue(all(not r[0] for r in executor.map(self.call, [cfg]*12)))
        self.assertEqual([len(s.calls) for s in self.servers], [9, 3])
        for i, s in enumerate(self.servers):
            self.assertLessEqual(s.peak, s.capacity)
            key, data = s.calls[0]
            self.assertEqual((key, data["model"]), (f"Bearer demo{i}", f"q{i}"))
            self.assertEqual((data["temperature"], data["top_p"]), (.1, .3) if i else (.22, .5))

    def test_auto(self):
        self.servers[0].delay = .15
        cfg = self.config("LocalLLM")
        with ThreadPoolExecutor(3) as executor:
            self.assertTrue(all(not r[0] for r in executor.map(self.call, [cfg]*18)))
        self.assertEqual([s.peak for s in self.servers], [1, 2])
        self.assertGreater(len(self.servers[1].calls), len(self.servers[0].calls))

    def test_round(self):
        cfg = self.config("LocalLLM", node_mode="round", user_thread_counts=1)
        self.assertEqual(cfg.worker_thread_counts, 1)
        for _ in range(4):
            self.assertFalse(self.call(cfg)[0])
        self.assertEqual([len(s.calls) for s in self.servers], [2, 2])

    def test_failover(self):
        self.servers[0].status = 503
        self.assertFalse(self.call(self.config())[0])
        self.assertEqual(len(self.servers[1].calls[0][1]["messages"]), 2)

    def translate_one(self, cfg, context):
        cfg.source_language, cfg.target_language = "japanese", "chinese_simplified"
        cfg.code_filter_switch = cfg.language_filter_switch = False
        cfg.round_limit = 1
        model = {"files": {"sample.txt": {"items": [{"source_text": "こんにちは"}]}}}
        with patch("Backend.application.translation_service.resolve_translation_config", return_value=cfg):
            return translate_model(model, context=context)

    def test_failed_over_translation_records_successful_model(self):
        self.servers[0].status = 503
        cfg = self.config(node_mode="round", model="default")
        result = self.translate_one(cfg, ExecutionContext())
        self.assertEqual(result["status"], "success", result["report"])
        self.assertEqual(next(result["model"].items_iter()).model, "q1")
        self.assertEqual(cfg.model, "default")
        self.assertEqual([len(server.calls) for server in self.servers], [1, 1])

    def test_stop_during_reconnect_does_not_charge_waiting_batch(self):
        for server in self.servers:
            server.status = 503
        cfg = self.config()
        context = ExecutionContext()
        waiting = threading.Event()
        cfg._node_pool.log = lambda _: waiting.set() if cfg._node_pool.paused else None
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(self.translate_one, cfg, context)
            try:
                self.assertTrue(waiting.wait(5))
            finally:
                context.cancel()
            result = future.result(timeout=5)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["report"]["usage"], {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0})
        self.assertEqual(result["report"]["statistics"]["error_requests"], 0)

    def test_recovery_and_cancel(self):
        for s in self.servers:
            s.status = 500
        cfg = self.config()
        with ThreadPoolExecutor(1) as executor:
            try:
                future = executor.submit(self.call, cfg)
                time.sleep(.6)
                self.assertFalse(future.done())
                self.servers[0].status = 200
                self.assertFalse(future.result(timeout=5)[0])
                self.servers[0].status = 503
                future = executor.submit(self.call, cfg)
                time.sleep(.5)
                self.stop.set()
                self.assertTrue(future.result(timeout=1)[0])
            finally:
                self.stop.set()

    def test_disable_and_permanent_failure(self):
        self.nodes[0]["enabled"] = False
        self.servers[1].status = 401
        self.assertTrue(self.call(self.config())[0])
        self.assertFalse(self.servers[0].calls)
        self.assertNotIn("_node_pool", self.config(multi_node=False, user_thread_counts=1)
                         .get_active_platform_configuration())
        self.nodes[1]["enabled"] = False
        with self.assertRaises(ValueError):
            self.config()
