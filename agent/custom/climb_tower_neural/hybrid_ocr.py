"""In-process hybrid CPU + WebGPU OCR accelerator for climb_tower_neural.

Routes eligible ``Context.run_recognition`` OCR calls directly to a local
``MaaFramework.dll`` instance (isolated from ``MaaAgentServer.dll``):
- ``only_rec=True`` or small ``det+rec`` ROIs -> local CPU EP (no dGPU wake / IPC overhead)
- medium/large ``det+rec`` ROIs -> local WebGPU EP (faster than DirectML & CPU, identical text)
- any unsupported/host-dependent case or error -> transparent fallback to host ``Context.run_recognition``
"""
from __future__ import annotations

import atexit
import ctypes
import functools
import json
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import numpy as np

if TYPE_CHECKING:
    from maa.define import (
        MaaImageBufferHandle,
        MaaImageListBufferHandle,
        MaaInferenceDeviceEnum,
        MaaInferenceExecutionProviderEnum,
        MaaRectHandle,
        MaaResourceHandle,
        MaaStringBufferHandle,
        MaaTaskerHandle,
        RecognitionDetail,
        Rect,
    )

DEFAULT_WEBGPU_AREA_THRESHOLD = 20_000
MAX_CONSECUTIVE_FAILURES = 3

_ALLOWED_OCR_PARAM_KEYS = frozenset({
    "expected",
    "roi",
    "roi_offset",
    "threshold",
    "replace",
    "order_by",
    "index",
    "only_rec",
    "engine",
    "model",
    "color_filter",
    "condition",
})

_V1_FLAT_RECO_KEYS = frozenset({
    "roi",
    "roi_offset",
    "expected",
    "threshold",
    "replace",
    "order_by",
    "index",
    "only_rec",
    "engine",
    "model",
    "color_filter",
    "condition",
    "template",
    "method",
    "green_mask",
    "lower",
    "upper",
    "count",
    "connected",
    "detector",
    "ratio",
    "labels",
    "custom_recognition",
    "custom_recognition_param",
    "all_of",
    "any_of",
})


def _env_enabled() -> bool:
    raw = os.getenv("MAA_HYBRID_OCR", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _env_area_threshold() -> int:
    raw = os.getenv("MAA_HYBRID_OCR_AREA_THRESHOLD", "").strip()
    if not raw:
        return DEFAULT_WEBGPU_AREA_THRESHOLD
    try:
        val = int(raw)
        return max(0, val)
    except ValueError:
        return DEFAULT_WEBGPU_AREA_THRESHOLD


def _is_rect4(val: Any) -> bool:
    if not isinstance(val, (list, tuple)) or len(val) != 4:
        return False
    return all(isinstance(v, int) and not isinstance(v, bool) for v in val)


def _normalize_bgr_image(value: Any) -> Optional[np.ndarray]:
    if not isinstance(value, np.ndarray) or value.dtype != np.uint8:
        return None
    if value.ndim == 2:
        value = value[:, :, np.newaxis]
    elif value.ndim != 3:
        return None
    h, w, c = value.shape
    if h <= 0 or w <= 0:
        return None
    if c == 1:
        out = np.empty((h, w, 3), dtype=np.uint8)
        out[:] = value
        value = out
    elif c == 4:
        value = value[:, :, :3]
    elif c != 3:
        return None
    if not value.flags["C_CONTIGUOUS"]:
        value = np.ascontiguousarray(value)
    return value


def _effective_roi_area(
    roi: list[int] | tuple[int, int, int, int],
    roi_offset: Optional[list[int] | tuple[int, int, int, int]],
    img_w: int,
    img_h: int,
) -> int:
    x, y, w, h = int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])
    if x < 0:
        x = img_w + x
    if y < 0:
        y = img_h + y
    if w == 0:
        w = img_w - x
    elif w < 0:
        x = x + w
        w = -w
    if h == 0:
        h = img_h - y
    elif h < 0:
        y = y + h
        h = -h
    if roi_offset is not None:
        ox, oy, ow, oh = int(roi_offset[0]), int(roi_offset[1]), int(roi_offset[2]), int(roi_offset[3])
        x += ox
        y += oy
        w += ow
        h += oh
    x1 = max(0, min(img_w, x))
    y1 = max(0, min(img_h, y))
    x2 = max(0, min(img_w, x + w))
    y2 = max(0, min(img_h, y + h))
    return max(0, x2 - x1) * max(0, y2 - y1)


class _NativeMaaFramework:
    """Isolated WinDLL binding to MaaFramework.dll, independent of MaaAgentServer.dll."""

    def __init__(self, dll_path: Path):
        self.dll_path = dll_path
        lib = ctypes.WinDLL(str(dll_path))
        self.lib = lib
        self._bind_api(lib)
        self._configure_local_globals()

    @staticmethod
    def resolve_dll_path() -> Path:
        from maa.library import Library

        candidates: list[Path] = []
        if Library.framework_libpath:
            candidates.append(Path(Library.framework_libpath))
        if Library.agent_server_libpath:
            candidates.append(Path(Library.agent_server_libpath).parent / "MaaFramework.dll")
        env_bin = os.getenv("MAAFW_BINARY_PATH")
        if env_bin:
            candidates.append(Path(env_bin) / "MaaFramework.dll")
        import maa

        candidates.append(Path(maa.__file__).resolve().parent / "bin" / "MaaFramework.dll")
        for path in candidates:
            if path.is_file():
                return path
        raise FileNotFoundError("MaaFramework.dll not found")

    @staticmethod
    def _bind_api(lib: ctypes.CDLL) -> None:
        from maa.define import (
            MaaActId,
            MaaBool,
            MaaGlobalOption,
            MaaId,
            MaaImageBufferHandle,
            MaaImageListBufferHandle,
            MaaNodeId,
            MaaOptionValue,
            MaaOptionValueSize,
            MaaRecoId,
            MaaRectHandle,
            MaaResId,
            MaaResOption,
            MaaResourceHandle,
            MaaSize,
            MaaStatus,
            MaaStringBufferHandle,
            MaaTaskId,
            MaaTaskerHandle,
        )

        lib.MaaGlobalSetOption.restype = MaaBool
        lib.MaaGlobalSetOption.argtypes = [MaaGlobalOption, MaaOptionValue, MaaOptionValueSize]

        lib.MaaResourceCreate.restype = MaaResourceHandle
        lib.MaaResourceCreate.argtypes = []
        lib.MaaResourceDestroy.restype = None
        lib.MaaResourceDestroy.argtypes = [MaaResourceHandle]
        lib.MaaResourceSetOption.restype = MaaBool
        lib.MaaResourceSetOption.argtypes = [
            MaaResourceHandle,
            MaaResOption,
            MaaOptionValue,
            MaaOptionValueSize,
        ]
        lib.MaaResourcePostOcrModel.restype = MaaResId
        lib.MaaResourcePostOcrModel.argtypes = [MaaResourceHandle, ctypes.c_char_p]
        lib.MaaResourceWait.restype = MaaStatus
        lib.MaaResourceWait.argtypes = [MaaResourceHandle, MaaResId]
        lib.MaaResourceLoaded.restype = MaaBool
        lib.MaaResourceLoaded.argtypes = [MaaResourceHandle]

        lib.MaaTaskerCreate.restype = MaaTaskerHandle
        lib.MaaTaskerCreate.argtypes = []
        lib.MaaTaskerDestroy.restype = None
        lib.MaaTaskerDestroy.argtypes = [MaaTaskerHandle]
        lib.MaaTaskerBindResource.restype = MaaBool
        lib.MaaTaskerBindResource.argtypes = [MaaTaskerHandle, MaaResourceHandle]
        lib.MaaTaskerPostRecognition.restype = MaaId
        lib.MaaTaskerPostRecognition.argtypes = [
            MaaTaskerHandle,
            ctypes.c_char_p,
            ctypes.c_char_p,
            MaaImageBufferHandle,
        ]
        lib.MaaTaskerWait.restype = MaaStatus
        lib.MaaTaskerWait.argtypes = [MaaTaskerHandle, MaaTaskId]
        lib.MaaTaskerGetTaskDetail.restype = MaaBool
        lib.MaaTaskerGetTaskDetail.argtypes = [
            MaaTaskerHandle,
            MaaTaskId,
            MaaStringBufferHandle,
            ctypes.POINTER(MaaNodeId),
            ctypes.POINTER(MaaSize),
            ctypes.POINTER(MaaStatus),
        ]
        lib.MaaTaskerGetNodeDetail.restype = MaaBool
        lib.MaaTaskerGetNodeDetail.argtypes = [
            MaaTaskerHandle,
            MaaNodeId,
            MaaStringBufferHandle,
            ctypes.POINTER(MaaRecoId),
            ctypes.POINTER(MaaActId),
            ctypes.POINTER(MaaBool),
        ]
        lib.MaaTaskerGetRecognitionDetail.restype = MaaBool
        lib.MaaTaskerGetRecognitionDetail.argtypes = [
            MaaTaskerHandle,
            MaaRecoId,
            MaaStringBufferHandle,
            MaaStringBufferHandle,
            ctypes.POINTER(MaaBool),
            MaaRectHandle,
            MaaStringBufferHandle,
            MaaImageBufferHandle,
            MaaImageListBufferHandle,
        ]
        lib.MaaTaskerClearCache.restype = MaaBool
        lib.MaaTaskerClearCache.argtypes = [MaaTaskerHandle]

        lib.MaaImageBufferCreate.restype = MaaImageBufferHandle
        lib.MaaImageBufferCreate.argtypes = []
        lib.MaaImageBufferDestroy.restype = None
        lib.MaaImageBufferDestroy.argtypes = [MaaImageBufferHandle]
        lib.MaaImageBufferSetRawData.restype = MaaBool
        lib.MaaImageBufferSetRawData.argtypes = [
            MaaImageBufferHandle,
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
        ]

        lib.MaaStringBufferCreate.restype = MaaStringBufferHandle
        lib.MaaStringBufferCreate.argtypes = []
        lib.MaaStringBufferDestroy.restype = None
        lib.MaaStringBufferDestroy.argtypes = [MaaStringBufferHandle]
        lib.MaaStringBufferGet.restype = ctypes.c_void_p
        lib.MaaStringBufferGet.argtypes = [MaaStringBufferHandle]
        lib.MaaStringBufferSize.restype = MaaSize
        lib.MaaStringBufferSize.argtypes = [MaaStringBufferHandle]

        lib.MaaRectCreate.restype = MaaRectHandle
        lib.MaaRectCreate.argtypes = []
        lib.MaaRectDestroy.restype = None
        lib.MaaRectDestroy.argtypes = [MaaRectHandle]
        lib.MaaRectGetX.restype = ctypes.c_int32
        lib.MaaRectGetX.argtypes = [MaaRectHandle]
        lib.MaaRectGetY.restype = ctypes.c_int32
        lib.MaaRectGetY.argtypes = [MaaRectHandle]
        lib.MaaRectGetW.restype = ctypes.c_int32
        lib.MaaRectGetW.argtypes = [MaaRectHandle]
        lib.MaaRectGetH.restype = ctypes.c_int32
        lib.MaaRectGetH.argtypes = [MaaRectHandle]

        lib.MaaImageListBufferCreate.restype = MaaImageListBufferHandle
        lib.MaaImageListBufferCreate.argtypes = []
        lib.MaaImageListBufferDestroy.restype = None
        lib.MaaImageListBufferDestroy.argtypes = [MaaImageListBufferHandle]

    def _configure_local_globals(self) -> None:
        from maa.define import MaaGlobalOptionEnum, MaaLoggingLevel

        false_val = ctypes.c_bool(False)
        for opt in (
            MaaGlobalOptionEnum.SaveDraw,
            MaaGlobalOptionEnum.SaveOnError,
            MaaGlobalOptionEnum.DebugMode,
            MaaGlobalOptionEnum.RecoImageRaw,
            MaaGlobalOptionEnum.RecoImageDraws,
        ):
            self.lib.MaaGlobalSetOption(opt, ctypes.byref(false_val), ctypes.sizeof(false_val))
        empty_log_dir = b""
        self.lib.MaaGlobalSetOption(MaaGlobalOptionEnum.LogDir, empty_log_dir, 0)
        off_level = MaaLoggingLevel(0)
        self.lib.MaaGlobalSetOption(
            MaaGlobalOptionEnum.StdoutLevel,
            ctypes.byref(off_level),
            ctypes.sizeof(off_level),
        )

    def read_string_buffer(self, handle: MaaStringBufferHandle) -> str:
        ptr = self.lib.MaaStringBufferGet(handle)
        size = int(self.lib.MaaStringBufferSize(handle))
        if not ptr or size <= 0:
            return ""
        return ctypes.string_at(ptr, size).decode("utf-8", errors="replace")

    def read_rect_buffer(self, handle: MaaRectHandle) -> Rect:
        from maa.define import Rect

        return Rect(
            int(self.lib.MaaRectGetX(handle)),
            int(self.lib.MaaRectGetY(handle)),
            int(self.lib.MaaRectGetW(handle)),
            int(self.lib.MaaRectGetH(handle)),
        )


class _LocalOcrWorker:
    """Single-EP MaaFramework Resource + Tasker worker with reusable native buffers."""

    def __init__(
        self,
        fw: _NativeMaaFramework,
        model_dir: Path,
        ep: MaaInferenceExecutionProviderEnum,
        device: MaaInferenceDeviceEnum,
        name: str,
    ):
        from maa.define import MaaResOptionEnum, Status

        self._fw = fw
        self.name = name
        self._lock = threading.Lock()
        self._closed = False
        self._res: Optional[MaaResourceHandle] = None
        self._tasker: Optional[MaaTaskerHandle] = None
        self._img_buf: Optional[MaaImageBufferHandle] = None
        self._raw_buf: Optional[MaaImageBufferHandle] = None
        self._draws_buf: Optional[MaaImageListBufferHandle] = None
        self._str_entry: Optional[MaaStringBufferHandle] = None
        self._str_name: Optional[MaaStringBufferHandle] = None
        self._str_algo: Optional[MaaStringBufferHandle] = None
        self._str_detail: Optional[MaaStringBufferHandle] = None
        self._rect_buf: Optional[MaaRectHandle] = None

        lib = fw.lib
        try:
            self._res = lib.MaaResourceCreate()
            if not self._res:
                raise RuntimeError(f"MaaResourceCreate failed ({name})")

            cep = ctypes.c_int32(int(ep))
            cdev = ctypes.c_int32(int(device))
            if not lib.MaaResourceSetOption(
                self._res,
                MaaResOptionEnum.InferenceExecutionProvider,
                ctypes.byref(cep),
                ctypes.sizeof(cep),
            ):
                raise RuntimeError(f"Set EP failed ({name})")
            if not lib.MaaResourceSetOption(
                self._res,
                MaaResOptionEnum.InferenceDevice,
                ctypes.byref(cdev),
                ctypes.sizeof(cdev),
            ):
                raise RuntimeError(f"Set Device failed ({name})")

            res_id = lib.MaaResourcePostOcrModel(self._res, str(model_dir).encode("utf-8"))
            status = Status(lib.MaaResourceWait(self._res, res_id))
            if not status.succeeded or not lib.MaaResourceLoaded(self._res):
                raise RuntimeError(f"Load OCR model failed ({name}): {model_dir}")

            self._tasker = lib.MaaTaskerCreate()
            if not self._tasker:
                raise RuntimeError(f"MaaTaskerCreate failed ({name})")
            if not lib.MaaTaskerBindResource(self._tasker, self._res):
                raise RuntimeError(f"MaaTaskerBindResource failed ({name})")

            self._img_buf = lib.MaaImageBufferCreate()
            self._raw_buf = lib.MaaImageBufferCreate()
            self._draws_buf = lib.MaaImageListBufferCreate()
            self._str_entry = lib.MaaStringBufferCreate()
            self._str_name = lib.MaaStringBufferCreate()
            self._str_algo = lib.MaaStringBufferCreate()
            self._str_detail = lib.MaaStringBufferCreate()
            self._rect_buf = lib.MaaRectCreate()
            if not all((
                self._img_buf,
                self._raw_buf,
                self._draws_buf,
                self._str_entry,
                self._str_name,
                self._str_algo,
                self._str_detail,
                self._rect_buf,
            )):
                raise RuntimeError(f"Buffer allocation failed ({name})")
        except Exception:
            self.close()
            raise

    def close(self, timeout: Optional[float] = None) -> None:
        if timeout is None:
            acquired = self._lock.acquire()
        else:
            acquired = self._lock.acquire(timeout=timeout)
        if not acquired:
            self._closed = True
            return
        try:
            if self._closed:
                return
            self._closed = True
            lib = self._fw.lib
            if self._tasker:
                lib.MaaTaskerDestroy(self._tasker)
                self._tasker = None
            if self._res:
                lib.MaaResourceDestroy(self._res)
                self._res = None
            if self._img_buf:
                lib.MaaImageBufferDestroy(self._img_buf)
                self._img_buf = None
            if self._raw_buf:
                lib.MaaImageBufferDestroy(self._raw_buf)
                self._raw_buf = None
            if self._draws_buf:
                lib.MaaImageListBufferDestroy(self._draws_buf)
                self._draws_buf = None
            for attr in ("_str_entry", "_str_name", "_str_algo", "_str_detail"):
                handle = getattr(self, attr)
                if handle:
                    lib.MaaStringBufferDestroy(handle)
                    setattr(self, attr, None)
            if self._rect_buf:
                lib.MaaRectDestroy(self._rect_buf)
                self._rect_buf = None
        finally:
            self._lock.release()

    def recognize(self, entry: str, param: dict[str, Any], image: np.ndarray) -> Optional[RecognitionDetail]:
        from maa.define import (
            AlgorithmEnum,
            MaaActId,
            MaaBool,
            MaaNodeId,
            MaaRecoId,
            MaaSize,
            MaaStatus,
            MaaTaskId,
            OCRResult,
            RecognitionDetail,
        )

        param_bytes = json.dumps(param, ensure_ascii=False).encode("utf-8")
        lib = self._fw.lib
        with self._lock:
            if self._closed or not self._tasker:
                return None
            if not lib.MaaImageBufferSetRawData(
                self._img_buf,
                image.ctypes.data,
                int(image.shape[1]),
                int(image.shape[0]),
                16,  # CV_8UC3
            ):
                return None

            task_id = int(
                lib.MaaTaskerPostRecognition(
                    self._tasker,
                    b"OCR",
                    param_bytes,
                    self._img_buf,
                )
            )
            if not task_id:
                return None

            try:
                lib.MaaTaskerWait(self._tasker, MaaTaskId(task_id))

                size = MaaSize()
                c_status = MaaStatus()
                if not lib.MaaTaskerGetTaskDetail(
                    self._tasker,
                    MaaTaskId(task_id),
                    self._str_entry,
                    None,
                    ctypes.byref(size),
                    ctypes.byref(c_status),
                ):
                    return None
                n_nodes = int(size.value)
                if n_nodes <= 0:
                    return None

                node_ids = (MaaNodeId * n_nodes)()
                if not lib.MaaTaskerGetTaskDetail(
                    self._tasker,
                    MaaTaskId(task_id),
                    self._str_entry,
                    node_ids,
                    ctypes.byref(size),
                    ctypes.byref(c_status),
                ):
                    return None

                node_id = int(node_ids[0])
                c_reco_id = MaaRecoId()
                c_act_id = MaaActId()
                c_completed = MaaBool()
                if not lib.MaaTaskerGetNodeDetail(
                    self._tasker,
                    MaaNodeId(node_id),
                    self._str_name,
                    ctypes.byref(c_reco_id),
                    ctypes.byref(c_act_id),
                    ctypes.byref(c_completed),
                ):
                    return None
                reco_id = int(c_reco_id.value)
                if not reco_id:
                    return None

                c_hit = MaaBool()
                if not lib.MaaTaskerGetRecognitionDetail(
                    self._tasker,
                    MaaRecoId(reco_id),
                    self._str_name,
                    self._str_algo,
                    ctypes.byref(c_hit),
                    self._rect_buf,
                    self._str_detail,
                    self._raw_buf,
                    self._draws_buf,
                ):
                    return None

                detail_str = self._fw.read_string_buffer(self._str_detail)
                algo_str = self._fw.read_string_buffer(self._str_algo) or "OCR"
                hit = bool(c_hit.value)
                box = self._fw.read_rect_buffer(self._rect_buf) if hit else None
            finally:
                lib.MaaTaskerClearCache(self._tasker)

        raw_detail = json.loads(detail_str) if detail_str else {}
        if algo_str == "OCR":
            all_results = [OCRResult(**row) for row in raw_detail.get("all", [])]
            filtered_results = [OCRResult(**row) for row in raw_detail.get("filtered", [])]
            raw_best = raw_detail.get("best")
            best_result = OCRResult(**raw_best) if raw_best else None
        else:
            all_results, filtered_results, best_result = [], [], None

        try:
            algorithm_enum: Any = AlgorithmEnum(algo_str)
        except ValueError:
            algorithm_enum = algo_str

        return RecognitionDetail(
            reco_id=reco_id,
            name=entry,
            algorithm=algorithm_enum,
            hit=hit,
            box=box,
            all_results=all_results,
            filtered_results=filtered_results,
            best_result=best_result,
            raw_detail=raw_detail,
            raw_image=np.empty((0, 0, 3), dtype=np.uint8),
            draw_images=[],
        )


class HybridOcrRouter:
    """Manages lazy CPU + WebGPU local workers and safe Context.run_recognition routing."""

    def __init__(self) -> None:
        self._init_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._active = False
        self._disabled_reason: Optional[str] = None
        self._tripped = False
        self._consecutive_failures = 0
        self._app_dir: Optional[Path] = None
        self._logger: Any = None
        self._area_threshold = _env_area_threshold()

        self._fw: Optional[_NativeMaaFramework] = None
        self._model_dir: Optional[Path] = None
        self._cpu_worker: Optional[_LocalOcrWorker] = None
        self._webgpu_worker: Optional[_LocalOcrWorker] = None
        self._webgpu_failed = False
        self._logged_ready = False
        self._logged_webgpu_ready = False
        self._logged_error = False

        self._node_cache: dict[str, Optional[dict[str, Any]]] = {}
        self._lang_model_dir: Optional[Path] = None

        self._orig_run_recognition: Any = None
        self._orig_get_node_data: Any = None
        self._orig_override_pipeline: Any = None
        self._context_cls: Any = None
        self._hook_installed = False

        self._tls = threading.local()
        self.stats = {
            "local_cpu": 0,
            "local_webgpu": 0,
            "host_fallback": 0,
            "local_errors": 0,
        }
        self.stats_ms = {
            "local_cpu": 0.0,
            "local_webgpu": 0.0,
            "host_fallback": 0.0,
        }

    def last_backend(self) -> Optional[str]:
        return getattr(self._tls, "last_backend", None)

    def _record_call(self, key: str, elapsed_ms: float = 0.0) -> None:
        with self._stats_lock:
            self.stats[key] = self.stats.get(key, 0) + 1
            if key in self.stats_ms:
                self.stats_ms[key] += elapsed_ms

    def _record_local_failure(self, worker_name: Optional[str], reason: str) -> None:
        tripped_webgpu = False
        tripped_all = False
        with self._stats_lock:
            self.stats["local_errors"] += 1
            self._consecutive_failures += 1
            count = self._consecutive_failures
            if count >= MAX_CONSECUTIVE_FAILURES:
                self._consecutive_failures = 0
                if worker_name == "local_webgpu" and not self._webgpu_failed:
                    self._webgpu_failed = True
                    tripped_webgpu = True
                else:
                    self._tripped = True
                    tripped_all = True

        if tripped_webgpu:
            self._log_debug(
                "[HybridOCR] local_webgpu 连续失败 %d 次（%s），本轮已熔断并切回本地 CPU",
                MAX_CONSECUTIVE_FAILURES,
                reason,
            )
        elif tripped_all:
            self._log_debug(
                "[HybridOCR] 本地 OCR 连续失败 %d 次（%s），本轮已熔断并回退 Host",
                MAX_CONSECUTIVE_FAILURES,
                reason,
            )
        else:
            self._log_once_error(f"[HybridOCR] 本地 OCR 执行异常，已自动回退 Host: {reason}")

    def _reset_consecutive_failures(self) -> None:
        with self._stats_lock:
            self._consecutive_failures = 0

    def install_context_hook(self) -> None:
        """Install lightweight Context hooks once (must run BEFORE profiler wraps Context)."""
        with self._init_lock:
            if self._hook_installed:
                return
            from maa.context import Context

            orig_reco = Context.run_recognition
            orig_get_node = Context.get_node_data
            orig_override = Context.override_pipeline
            router = self

            @functools.wraps(orig_reco)
            def hybrid_run_recognition(self_ctx, entry, image, pipeline_override=None):
                active = router._active
                if active and router._disabled_reason is None and not router._tripped:
                    detail = router._try_local_ocr(self_ctx, entry, image, pipeline_override)
                    if detail is not None:
                        return detail
                t0 = time.perf_counter() if active else 0.0
                result = orig_reco(self_ctx, entry, image, pipeline_override)
                if active:
                    router._record_call("host_fallback", (time.perf_counter() - t0) * 1000.0)
                router._tls.last_backend = "host"
                return result

            @functools.wraps(orig_override)
            def tracked_override_pipeline(self_ctx, pipeline_override):
                router.reset_cache()
                return orig_override(self_ctx, pipeline_override)

            self._orig_run_recognition = orig_reco
            self._orig_get_node_data = orig_get_node
            self._orig_override_pipeline = orig_override
            self._context_cls = Context
            Context.run_recognition = hybrid_run_recognition
            Context.override_pipeline = tracked_override_pipeline
            self._hook_installed = True
            atexit.register(self._atexit_close)

    def activate(self, app_dir: Path, logger: Any = None) -> None:
        with self._init_lock:
            if self._disabled_reason == "closed":
                return
            self._app_dir = Path(app_dir).resolve()
            if logger is not None:
                self._logger = logger
            self._area_threshold = _env_area_threshold()
            if not _env_enabled():
                self._active = False
                self._disabled_reason = "disabled_by_env"
                return
            self._tripped = False
            self._consecutive_failures = 0
            self._active = True

    def deactivate(self) -> None:
        self._active = False
        self.reset_cache()

    def reset_cache(self) -> None:
        with self._cache_lock:
            self._node_cache.clear()
            self._lang_model_dir = None

    def log_summary(self, *, reset: bool = True) -> None:
        with self._stats_lock:
            snap = dict(self.stats)
            snap_ms = dict(self.stats_ms)
            if reset:
                for k in self.stats:
                    self.stats[k] = 0
                for k in self.stats_ms:
                    self.stats_ms[k] = 0.0
        if self._logger is None:
            return
        total_any = (
            snap["local_cpu"]
            + snap["local_webgpu"]
            + snap["host_fallback"]
            + snap["local_errors"]
        )
        if total_any == 0:
            return
        self._log_debug(
            "[HybridOCR] 本轮统计: local_cpu=%d (%.0fms), local_webgpu=%d (%.0fms), "
            "host=%d (%.0fms), errors=%d, tripped=%s",
            snap["local_cpu"],
            snap_ms["local_cpu"],
            snap["local_webgpu"],
            snap_ms["local_webgpu"],
            snap["host_fallback"],
            snap_ms["host_fallback"],
            snap["local_errors"],
            self._tripped,
        )

    def _atexit_close(self) -> None:
        self.close(timeout=2.0)

    def close(self, timeout: Optional[float] = None) -> None:
        with self._init_lock:
            self._active = False
            self._disabled_reason = "closed"
            if self._cpu_worker is not None:
                self._cpu_worker.close(timeout=timeout)
                self._cpu_worker = None
            if self._webgpu_worker is not None:
                self._webgpu_worker.close(timeout=timeout)
                self._webgpu_worker = None
            self._model_dir = None

    def _get_base_node(self, context: Any, entry: str) -> Optional[dict[str, Any]]:
        with self._cache_lock:
            if entry in self._node_cache:
                return self._node_cache[entry]
        # Use raw Context.get_node_data to avoid extra profiler spans on cache misses
        # while still honoring the exact active host pipeline.
        if (
            self._orig_get_node_data is not None
            and self._context_cls is not None
            and isinstance(context, self._context_cls)
        ):
            data = self._orig_get_node_data(context, entry)
        else:
            data = context.get_node_data(entry)
        with self._cache_lock:
            self._node_cache[entry] = data
        return data

    def _resolve_model_dir(self, context: Any) -> Optional[Path]:
        with self._cache_lock:
            if self._lang_model_dir is not None:
                return self._lang_model_dir
        if self._app_dir is None:
            return None
        lang = "cn"
        try:
            from .language import normalize_language

            lang_node = self._get_base_node(context, "星塔_节点_进行对话选择_agent") or {}
            lang = normalize_language(lang_node.get("attach", {}).get("lang_type", "cn"))
        except Exception:
            lang = "cn"

        base_dir = self._app_dir / "resource" / "base" / "model" / "ocr"
        kr_dir = self._app_dir / "resource" / "kr" / "model" / "ocr"
        chosen = kr_dir if lang == "kr" and kr_dir.is_dir() else base_dir
        if not chosen.is_dir():
            return None
        with self._cache_lock:
            self._lang_model_dir = chosen
        return chosen

    def _resolve_ocr_param(
        self,
        context: Any,
        entry: str,
        pipeline_override: Optional[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        if not isinstance(entry, str) or not entry:
            return None

        base_node = self._get_base_node(context, entry)
        override_node: Optional[dict[str, Any]] = None
        if pipeline_override is not None:
            if not isinstance(pipeline_override, dict):
                return None
            if entry not in pipeline_override and any(k in _V1_FLAT_RECO_KEYS for k in pipeline_override):
                return None
            raw_ov = pipeline_override.get(entry)
            if raw_ov is not None:
                if not isinstance(raw_ov, dict):
                    return None
                override_node = raw_ov

        if base_node is None and override_node is None:
            return None

        # Check node-level enabled / inverse flags (host semantics take precedence)
        enabled = True
        inverse = False
        if isinstance(base_node, dict):
            if "enabled" in base_node:
                enabled = bool(base_node["enabled"])
            if "inverse" in base_node:
                inverse = bool(base_node["inverse"])
        if override_node is not None:
            if any(k in _V1_FLAT_RECO_KEYS for k in override_node):
                return None
            if "enabled" in override_node:
                enabled = bool(override_node["enabled"])
            if "inverse" in override_node:
                inverse = bool(override_node["inverse"])
        if not enabled or inverse:
            return None

        reco_type: Optional[str] = None
        param: dict[str, Any] = {}

        if isinstance(base_node, dict):
            base_reco = base_node.get("recognition")
            if isinstance(base_reco, dict):
                reco_type = base_reco.get("type")
                base_param = base_reco.get("param")
                if isinstance(base_param, dict):
                    param.update(base_param)
            elif isinstance(base_reco, str):
                return None

        if override_node is not None and "recognition" in override_node:
            ov_reco = override_node["recognition"]
            if not isinstance(ov_reco, dict):
                return None
            ov_type = ov_reco.get("type")
            if ov_type is not None:
                if ov_type != reco_type:
                    # Changing recognition type clears inherited params from a different type
                    param = {}
                reco_type = ov_type
            ov_param = ov_reco.get("param")
            if ov_param is not None:
                if not isinstance(ov_param, dict):
                    return None
                param.update(ov_param)

        if reco_type != "OCR":
            return None

        # Validate every parameter against safe standalone JOCR subset
        if not set(param).issubset(_ALLOWED_OCR_PARAM_KEYS):
            return None

        roi = param.get("roi")
        if not _is_rect4(roi):
            return None

        roi_offset = param.get("roi_offset")
        if roi_offset is not None and not _is_rect4(roi_offset):
            return None

        if param.get("color_filter"):
            return None

        engine = param.get("engine")
        if engine not in (None, "", "Default"):
            return None

        if param.get("model"):
            return None

        if param.get("condition"):
            return None

        return param

    def _ensure_workers(self, model_dir: Path, need_webgpu: bool) -> Optional[_LocalOcrWorker]:
        from maa.define import MaaInferenceDeviceEnum, MaaInferenceExecutionProviderEnum

        with self._init_lock:
            if not self._active or self._disabled_reason is not None or self._tripped:
                return None

            # If model_dir changed (e.g., user switched between KR and non-KR server), reload workers
            if self._model_dir is not None and self._model_dir != model_dir:
                if self._cpu_worker is not None:
                    self._cpu_worker.close()
                    self._cpu_worker = None
                if self._webgpu_worker is not None:
                    self._webgpu_worker.close()
                    self._webgpu_worker = None
                self._webgpu_failed = False
                self._model_dir = None

            if self._fw is None:
                try:
                    self._fw = _NativeMaaFramework(_NativeMaaFramework.resolve_dll_path())
                except Exception as exc:
                    self._disabled_reason = f"dll_load_failed: {exc}"
                    self._log_once_error(f"[HybridOCR] 加载本地 MaaFramework.dll 失败，回退至 Host: {exc}")
                    return None

            if self._cpu_worker is None:
                try:
                    self._cpu_worker = _LocalOcrWorker(
                        self._fw,
                        model_dir,
                        MaaInferenceExecutionProviderEnum.CPU,
                        MaaInferenceDeviceEnum.CPU,
                        name="local_cpu",
                    )
                    self._model_dir = model_dir
                    if not self._logged_ready:
                        self._logged_ready = True
                        self._log_debug(
                            "[HybridOCR] 本地混合 OCR 已就绪（CPU + WebGPU 按需启用，WebGPU 面积阈值=%d px²，模型=%s）",
                            self._area_threshold,
                            model_dir.parents[1].name,
                        )
                except Exception as exc:
                    self._disabled_reason = f"cpu_init_failed: {exc}"
                    self._log_once_error(f"[HybridOCR] 本地 CPU OCR 初始化失败，回退至 Host: {exc}")
                    return None

            if need_webgpu and not self._webgpu_failed:
                if self._webgpu_worker is None:
                    try:
                        self._webgpu_worker = _LocalOcrWorker(
                            self._fw,
                            model_dir,
                            MaaInferenceExecutionProviderEnum.WebGPU,
                            MaaInferenceDeviceEnum.Auto,
                            name="local_webgpu",
                        )
                        if not self._logged_webgpu_ready:
                            self._logged_webgpu_ready = True
                            self._log_debug("[HybridOCR] 本地 WebGPU OCR 引擎已启用（用于中大 ROI det+rec）")
                    except Exception as exc:
                        self._webgpu_failed = True
                        self._log_debug("[HybridOCR] 本地 WebGPU 初始化失败，中大 ROI 将使用本地 CPU: %s", exc)
                if self._webgpu_worker is not None:
                    return self._webgpu_worker

            return self._cpu_worker

    def _log_debug(self, message: str, *args: Any) -> None:
        if self._logger is not None:
            self._logger.debug(message, *args)

    def _log_once_error(self, message: str) -> None:
        if not self._logged_error and self._logger is not None:
            self._logged_error = True
            self._logger.debug(message)

    def _try_local_ocr(
        self,
        context: Any,
        entry: str,
        image: Any,
        pipeline_override: Optional[dict[str, Any]],
    ) -> Optional[RecognitionDetail]:
        worker_name: Optional[str] = None
        try:
            param = self._resolve_ocr_param(context, entry, pipeline_override)
            if param is None:
                return None

            bgr = _normalize_bgr_image(image)
            if bgr is None:
                return None

            model_dir = self._resolve_model_dir(context)
            if model_dir is None:
                return None

            only_rec = bool(param.get("only_rec", False))
            if only_rec:
                need_webgpu = False
            else:
                area = _effective_roi_area(
                    param["roi"],
                    param.get("roi_offset"),
                    int(bgr.shape[1]),
                    int(bgr.shape[0]),
                )
                need_webgpu = area >= self._area_threshold

            worker = self._ensure_workers(model_dir, need_webgpu=need_webgpu)
            if worker is None:
                return None
            worker_name = worker.name

            t0 = time.perf_counter()
            detail = worker.recognize(entry, param, bgr)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if detail is None:
                self._record_local_failure(worker_name, f"{worker_name} returned None")
                return None

            self._reset_consecutive_failures()
            self._tls.last_backend = worker_name
            self._record_call(worker_name, elapsed_ms)
            return detail
        except Exception as exc:
            self._record_local_failure(worker_name, str(exc))
            return None


_router = HybridOcrRouter()


def install_context_hook() -> None:
    _router.install_context_hook()


def activate(app_dir: Path, logger: Any = None) -> None:
    _router.activate(app_dir, logger=logger)


def deactivate() -> None:
    _router.deactivate()


def reset_cache() -> None:
    _router.reset_cache()


def log_summary(*, reset: bool = True) -> None:
    _router.log_summary(reset=reset)


def last_backend() -> Optional[str]:
    return _router.last_backend()
