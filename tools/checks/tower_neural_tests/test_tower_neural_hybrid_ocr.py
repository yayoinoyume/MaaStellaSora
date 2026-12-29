"""Pure-logic unit tests for the in-process hybrid OCR router (no Windows DLL required)."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "agent") not in sys.path:
    sys.path.insert(0, str(ROOT / "agent"))

from custom.climb_tower_neural import hybrid_ocr


class _FakeContext:
    def __init__(self, nodes):
        self._nodes = nodes

    def get_node_data(self, entry):
        return self._nodes.get(entry)


class _FakeWorker:
    def __init__(self, name, results):
        self.name = name
        self._results = list(results)
        self.calls = []

    def recognize(self, entry, param, image):
        self.calls.append((entry, dict(param), image.shape))
        if not self._results:
            return None
        nxt = self._results.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    def close(self, timeout=None):
        pass


class HybridOcrHelpersTests(unittest.TestCase):
    def test_effective_roi_area_handles_negative_zero_and_offset(self):
        self.assertEqual(hybrid_ocr._effective_roi_area([10, 20, 100, 50], None, 1280, 720), 5000)
        self.assertEqual(hybrid_ocr._effective_roi_area([1000, 600, 0, 0], None, 1280, 720), 280 * 120)
        self.assertEqual(hybrid_ocr._effective_roi_area([-100, -50, 100, 50], None, 1280, 720), 5000)
        self.assertEqual(hybrid_ocr._effective_roi_area([100, 100, -40, -25], None, 1280, 720), 1000)
        self.assertEqual(
            hybrid_ocr._effective_roi_area([10, 10, 100, 50], [0, 0, 20, 10], 1280, 720),
            120 * 60,
        )
        # Clamped to image bounds
        self.assertEqual(hybrid_ocr._effective_roi_area([1200, 700, 200, 100], None, 1280, 720), 80 * 20)

    def test_normalize_bgr_image(self):
        bgr = np.zeros((32, 48, 3), dtype=np.uint8)
        out = hybrid_ocr._normalize_bgr_image(bgr)
        self.assertIsNotNone(out)
        self.assertEqual(out.shape, (32, 48, 3))
        self.assertTrue(out.flags["C_CONTIGUOUS"])

        bgra = np.zeros((16, 20, 4), dtype=np.uint8)
        self.assertEqual(hybrid_ocr._normalize_bgr_image(bgra).shape, (16, 20, 3))

        gray = np.zeros((16, 20), dtype=np.uint8)
        self.assertEqual(hybrid_ocr._normalize_bgr_image(gray).shape, (16, 20, 3))

        non_contig = bgr[:, ::2, :]
        out_nc = hybrid_ocr._normalize_bgr_image(non_contig)
        self.assertIsNotNone(out_nc)
        self.assertTrue(out_nc.flags["C_CONTIGUOUS"])

        self.assertIsNone(hybrid_ocr._normalize_bgr_image(np.zeros((10, 10, 3), dtype=np.float32)))
        self.assertIsNone(hybrid_ocr._normalize_bgr_image(np.zeros((0, 10, 3), dtype=np.uint8)))


class HybridOcrParamResolutionTests(unittest.TestCase):
    def _router(self):
        return hybrid_ocr.HybridOcrRouter()

    def test_resolves_valid_v2_ocr_and_merges_override(self):
        ctx = _FakeContext({
            "NodeA": {
                "recognition": {
                    "type": "OCR",
                    "param": {"roi": [10, 20, 100, 40], "only_rec": True},
                }
            }
        })
        router = self._router()
        param = router._resolve_ocr_param(
            ctx,
            "NodeA",
            {"NodeA": {"recognition": {"param": {"expected": ["123"]}}}},
        )
        self.assertEqual(param, {"roi": [10, 20, 100, 40], "only_rec": True, "expected": ["123"]})

    def test_rejects_v1_flat_override_both_entry_and_top_level(self):
        ctx = _FakeContext({
            "NodeA": {
                "recognition": {"type": "OCR", "param": {"roi": [10, 20, 100, 40]}}
            }
        })
        router = self._router()
        self.assertIsNone(router._resolve_ocr_param(ctx, "NodeA", {"roi": [0, 0, 50, 50]}))
        self.assertIsNone(router._resolve_ocr_param(ctx, "NodeA", {"NodeA": {"roi": [0, 0, 50, 50]}}))

    def test_rejects_unsupported_flags_and_params(self):
        ctx = _FakeContext({
            "ColorFilterNode": {
                "recognition": {"type": "OCR", "param": {"roi": [0, 0, 50, 50], "color_filter": "White"}}
            },
            "NoRoiNode": {
                "recognition": {"type": "OCR", "param": {}}
            },
            "InverseNode": {
                "inverse": True,
                "recognition": {"type": "OCR", "param": {"roi": [0, 0, 50, 50]}},
            },
            "DisabledNode": {
                "enabled": False,
                "recognition": {"type": "OCR", "param": {"roi": [0, 0, 50, 50]}},
            },
            "TemplateNode": {
                "recognition": {"type": "TemplateMatch", "param": {"roi": [0, 0, 50, 50]}}
            },
            "UnknownParamNode": {
                "recognition": {"type": "OCR", "param": {"roi": [0, 0, 50, 50], "future_opt": 1}}
            },
        })
        router = self._router()
        for name in (
            "ColorFilterNode",
            "NoRoiNode",
            "InverseNode",
            "DisabledNode",
            "TemplateNode",
            "UnknownParamNode",
        ):
            self.assertIsNone(router._resolve_ocr_param(ctx, name, None), msg=name)

    def test_switching_reco_type_in_override_clears_old_params(self):
        ctx = _FakeContext({
            "SwitchNode": {
                "recognition": {"type": "TemplateMatch", "param": {"template": ["a.png"], "roi": [0, 0, 50, 50]}}
            }
        })
        router = self._router()
        param = router._resolve_ocr_param(
            ctx,
            "SwitchNode",
            {"SwitchNode": {"recognition": {"type": "OCR", "param": {"roi": [1, 2, 30, 40]}}}},
        )
        self.assertEqual(param, {"roi": [1, 2, 30, 40]})


class HybridOcrRoutingAndCircuitBreakerTests(unittest.TestCase):
    def _setup_router(self, cpu_worker, webgpu_worker=None, area_threshold=20_000):
        router = hybrid_ocr.HybridOcrRouter()
        logger = MagicMock()
        router._active = True
        router._logger = logger
        router._area_threshold = area_threshold
        router._resolve_model_dir = lambda ctx: Path(".")

        def fake_ensure(model_dir, need_webgpu):
            if router._tripped or not router._active or router._disabled_reason is not None:
                return None
            if need_webgpu and not router._webgpu_failed and webgpu_worker is not None:
                return webgpu_worker
            return cpu_worker

        router._ensure_workers = fake_ensure
        return router, logger

    def test_routes_only_rec_and_small_roi_to_cpu_and_large_roi_to_webgpu(self):
        cpu_detail = SimpleNamespace(hit=True, name="cpu")
        gpu_detail = SimpleNamespace(hit=True, name="gpu")
        cpu_worker = _FakeWorker("local_cpu", [cpu_detail, cpu_detail])
        gpu_worker = _FakeWorker("local_webgpu", [gpu_detail])
        router, _ = self._setup_router(cpu_worker, gpu_worker, area_threshold=20_000)

        ctx = _FakeContext({
            "LargeOnlyRec": {
                "recognition": {"type": "OCR", "param": {"roi": [0, 0, 600, 100], "only_rec": True}}
            },
            "SmallDetRec": {
                "recognition": {"type": "OCR", "param": {"roi": [0, 0, 100, 40]}}
            },
            "LargeDetRec": {
                "recognition": {"type": "OCR", "param": {"roi": [0, 0, 580, 330]}}
            },
        })
        img = np.zeros((720, 1280, 3), dtype=np.uint8)

        self.assertIs(router._try_local_ocr(ctx, "LargeOnlyRec", img, None), cpu_detail)
        self.assertEqual(router.last_backend(), "local_cpu")
        self.assertIs(router._try_local_ocr(ctx, "SmallDetRec", img, None), cpu_detail)
        self.assertIs(router._try_local_ocr(ctx, "LargeDetRec", img, None), gpu_detail)
        self.assertEqual(router.last_backend(), "local_webgpu")
        self.assertEqual(router.stats["local_cpu"], 2)
        self.assertEqual(router.stats["local_webgpu"], 1)

    def test_webgpu_consecutive_none_trips_webgpu_and_falls_back_to_cpu(self):
        cpu_detail = SimpleNamespace(hit=True, name="cpu_ok")
        cpu_worker = _FakeWorker("local_cpu", [cpu_detail])
        gpu_worker = _FakeWorker("local_webgpu", [None, None, None])
        router, _ = self._setup_router(cpu_worker, gpu_worker, area_threshold=20_000)

        ctx = _FakeContext({
            "LargeDetRec": {
                "recognition": {"type": "OCR", "param": {"roi": [0, 0, 580, 330]}}
            }
        })
        img = np.zeros((720, 1280, 3), dtype=np.uint8)

        for _ in range(hybrid_ocr.MAX_CONSECUTIVE_FAILURES):
            self.assertIsNone(router._try_local_ocr(ctx, "LargeDetRec", img, None))

        self.assertTrue(router._webgpu_failed)
        self.assertFalse(router._tripped)
        self.assertEqual(router.stats["local_errors"], hybrid_ocr.MAX_CONSECUTIVE_FAILURES)
        # Next call automatically uses local CPU instead of WebGPU
        self.assertIs(router._try_local_ocr(ctx, "LargeDetRec", img, None), cpu_detail)
        self.assertEqual(router.last_backend(), "local_cpu")

    def test_cpu_consecutive_none_trips_router_and_activate_resets(self):
        cpu_worker = _FakeWorker("local_cpu", [None, None, None, SimpleNamespace(hit=True)])
        router, logger = self._setup_router(cpu_worker, None)
        ctx = _FakeContext({
            "SmallNode": {
                "recognition": {"type": "OCR", "param": {"roi": [0, 0, 100, 40]}}
            }
        })
        img = np.zeros((720, 1280, 3), dtype=np.uint8)

        for _ in range(hybrid_ocr.MAX_CONSECUTIVE_FAILURES):
            self.assertIsNone(router._try_local_ocr(ctx, "SmallNode", img, None))

        self.assertTrue(router._tripped)
        self.assertEqual(len(cpu_worker.calls), hybrid_ocr.MAX_CONSECUTIVE_FAILURES)
        # Subsequent call does not touch worker once tripped
        self.assertIsNone(router._try_local_ocr(ctx, "SmallNode", img, None))
        self.assertEqual(len(cpu_worker.calls), hybrid_ocr.MAX_CONSECUTIVE_FAILURES)

        # log_summary logs even when local total == 0 (non-silent)
        router.log_summary(reset=True)
        debug_msgs = [call.args[0] for call in logger.debug.call_args_list]
        self.assertTrue(any("本轮统计" in m for m in debug_msgs))
        self.assertEqual(router.stats["local_errors"], 0)

        # activate resets tripped flag for the next task
        router.activate(Path("."), logger=logger)
        self.assertFalse(router._tripped)


if __name__ == "__main__":
    unittest.main()
