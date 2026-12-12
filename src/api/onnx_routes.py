"""Local ONNX model management routes.

Second domain lifted out of ``web_api.create_app``, following the shape of
:mod:`src.api.runtime_routes`. ``src.onnx_stt`` stays behind function-local
imports so cloud-only startup does not load onnxruntime unless an ONNX route is
actually requested.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass, field
from typing import Any, Protocol

from aiohttp import web
from loguru import logger

from src import cohere_model as cohere
from src.config import Config
from src.runtime.task_supervisor import AsyncTaskSupervisor

_PROGRESS_BROADCAST_DRAIN_SECONDS = 2.0


class OnnxControllerPort(Protocol):
    """WebSocket notifications and durable recording reservations."""

    async def broadcast(self, payload: dict[str, Any]) -> None: ...

    def is_onnx_model_in_use(self, model_id: str) -> bool: ...


@dataclass
class OnnxRoutesService:
    """Dependencies the ONNX domain needs from the surrounding app."""

    controller: OnnxControllerPort
    progress_scopes: set[AsyncTaskSupervisor] = field(default_factory=set)
    accepting_downloads: bool = True

    def open_progress_scope(self, *, model_id: str) -> AsyncTaskSupervisor | None:
        """Create request-local ownership while the application is accepting work."""

        if not self.accepting_downloads:
            return None
        scope = AsyncTaskSupervisor(owner=f"ONNX download ({model_id})")
        self.progress_scopes.add(scope)
        return scope

    def release_progress_scope(self, scope: AsyncTaskSupervisor) -> None:
        """Release an empty scope; pending tasks stay strongly owned by the app."""

        if scope.pending_count == 0:
            self.progress_scopes.discard(scope)


APP_ONNX_SERVICE: web.AppKey[OnnxRoutesService] = web.AppKey(
    "onnx_routes_service",
    OnnxRoutesService,
)


def _service(request: web.Request) -> OnnxRoutesService:
    return request.app[APP_ONNX_SERVICE]


async def list_models(request: web.Request) -> web.Response:
    """List available ONNX models with download status."""
    try:

        def _load_onnx_models() -> dict[str, Any]:
            from src.onnx_stt import is_onnx_available, list_available_models

            if not is_onnx_available():
                return {
                    "available": False,
                    "message": "onnx-asr library not installed. Run: pip install onnx-asr[cpu,hub]",
                    "models": [],
                }

            models = list_available_models(quantization=Config.ONNX_QUANTIZATION)
            return {
                "available": True,
                "models": models,
                "currentModel": Config.ONNX_MODEL,
                "quantization": Config.ONNX_QUANTIZATION,
            }

        payload = await asyncio.to_thread(_load_onnx_models)
        return web.json_response(payload)
    except ImportError as e:
        return web.json_response(
            {
                "available": False,
                "message": str(e),
                "models": [],
            }
        )
    except Exception as e:
        logger.exception("Failed to list ONNX models")
        return web.json_response({"message": str(e)}, status=500)


async def model_status(request: web.Request) -> web.Response:
    """Get status of a specific ONNX model."""
    model_id = request.match_info.get("model_id", "")
    if not model_id:
        return web.json_response({"message": "Missing model ID"}, status=400)
    quantization = request.query.get("quantization") or cohere.default_quantization(model_id, Config.ONNX_QUANTIZATION)

    try:

        def load_status() -> dict[str, Any] | None:
            from src.onnx_stt import model_details

            return model_details(model_id, quantization)

        status = await asyncio.to_thread(load_status)
        if status is None:
            return web.json_response({"message": "Unknown model"}, status=404)
        return web.json_response(status)
    except Exception as e:
        return web.json_response({"message": str(e)}, status=500)


async def download_model_route(request: web.Request) -> web.Response:
    """Download an ONNX model from Hugging Face."""
    service = _service(request)
    progress_tasks: AsyncTaskSupervisor | None = None
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return web.json_response({"message": "JSON body must be an object"}, status=400)

    model_id = body.get("modelId", "")
    if not isinstance(model_id, str) or not model_id:
        return web.json_response({"message": "Missing modelId"}, status=400)
    quantization = body.get("quantization") or cohere.default_quantization(model_id, Config.ONNX_QUANTIZATION)
    if not isinstance(quantization, str):
        return web.json_response({"message": "Invalid quantization"}, status=400)

    try:
        from src.onnx_stt import download_model, get_model_status

        def download_preflight() -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
            from src.onnx_stt import get_model_info, is_model_downloading

            info = get_model_info(model_id)
            if not info:
                return None, None, False
            status = get_model_status(model_id, quantization=quantization)
            return info, status, is_model_downloading(model_id)

        info, status, downloading = await asyncio.to_thread(download_preflight)
        if not info:
            return web.json_response({"message": "Unknown model"}, status=404)

        assert status is not None
        if status.get("downloaded"):
            return web.json_response(
                {
                    "success": True,
                    "message": "Model already downloaded",
                    "modelId": model_id,
                }
            )

        if downloading:
            return web.json_response(
                {
                    "success": False,
                    "message": "Download already in progress",
                    "modelId": model_id,
                },
                status=409,
            )

        controller = service.controller
        loop = asyncio.get_running_loop()
        progress_tasks = service.open_progress_scope(model_id=model_id)
        if progress_tasks is None:
            return web.json_response(
                {"message": "ONNX model service is shutting down"},
                status=503,
            )

        def on_progress(progress: float, message: str) -> None:
            status_value = "downloading"
            if progress < 0:
                status_value = "error"
            elif progress >= 100:
                status_value = "ready"

            payload = {
                "type": "onnx_download_progress",
                "modelId": model_id,
                "quantization": quantization,
                "progress": progress,
                "status": status_value,
                "message": message,
            }

            def broadcast_progress() -> Awaitable[None]:
                return controller.broadcast(payload)

            progress_tasks.submit(
                loop,
                broadcast_progress,
                name="onnx_download_progress_broadcast",
            )

        logger.info(f"Starting ONNX model download: {model_id}")
        success = await download_model(model_id, quantization=quantization, on_progress=on_progress)

        # Progress callbacks originate on the download worker and hop onto this
        # loop. Join them before the authoritative final event so a slow client
        # cannot observe "ready" followed by stale "downloading" state.
        progress_pending = await progress_tasks.close(
            timeout_seconds=_PROGRESS_BROADCAST_DRAIN_SECONDS,
        )
        if progress_pending:
            logger.warning(
                "Cancelling {} stalled ONNX progress broadcast(s) before final status",
                progress_pending,
            )
            await progress_tasks.drain(
                timeout_seconds=_PROGRESS_BROADCAST_DRAIN_SECONDS,
                cancel=True,
            )

        final_status = await asyncio.to_thread(
            get_model_status,
            model_id,
            quantization=quantization,
        )
        await controller.broadcast(
            {
                "type": "onnx_download_progress",
                "modelId": model_id,
                "quantization": quantization,
                "progress": final_status.get("progress", 0.0),
                "status": final_status.get("status", "error" if not success else "ready"),
                "message": final_status.get("message", ""),
            }
        )

        if success:
            return web.json_response(
                {
                    "success": True,
                    "message": "Model downloaded successfully",
                    "modelId": model_id,
                    "quantization": quantization,
                }
            )
        failure = "Download failed"
        if model_id == cohere.MODEL_ID:
            failure = (
                cohere.VERIFICATION_ERROR
                if final_status.get("message") == cohere.VERIFICATION_ERROR
                else cohere.DOWNLOAD_ERROR
            )
        return web.json_response(
            {
                "success": False,
                "message": failure,
                "modelId": model_id,
                "quantization": quantization,
            },
            status=500,
        )

    except ValueError as e:
        return web.json_response({"message": str(e)}, status=400)
    except Exception as exc:
        logger.error("Model download failed for {} (error_type={})", model_id, type(exc).__name__)
        message = cohere.DOWNLOAD_ERROR if model_id == cohere.MODEL_ID else "Download failed"
        return web.json_response({"message": message}, status=500)
    finally:
        if progress_tasks is not None:
            remaining = await progress_tasks.close(
                timeout_seconds=_PROGRESS_BROADCAST_DRAIN_SECONDS,
                cancel=True,
            )
            if remaining:
                logger.warning(
                    "ONNX download cleanup left {} progress broadcast task(s) pending",
                    remaining,
                )
            service.release_progress_scope(progress_tasks)


async def delete_model_route(request: web.Request) -> web.Response:
    """Delete a downloaded ONNX model from cache."""
    model_id = request.match_info.get("model_id", "")
    if not model_id:
        return web.json_response({"message": "Missing model ID"}, status=400)
    quantization = request.query.get("quantization") or cohere.default_quantization(model_id, Config.ONNX_QUANTIZATION)

    controller = _service(request).controller
    try:

        def delete_local_model() -> tuple[str, bool]:
            from src.onnx_catalog import ModelBusyError
            from src.onnx_stt import delete_model, get_model_info, is_model_downloading

            info = get_model_info(model_id)
            if not info:
                return "unknown", False
            if is_model_downloading(model_id):
                return "downloading", False
            try:
                return "deleted", delete_model(
                    model_id, quantization=quantization, reserved=controller.is_onnx_model_in_use
                )
            except ModelBusyError:
                return "in_use", False

        delete_state, success = await asyncio.to_thread(delete_local_model)
        if delete_state == "unknown":
            return web.json_response({"message": "Unknown model"}, status=404)
        if delete_state == "in_use":
            return web.json_response(
                {
                    "code": "model_in_use",
                    "message": "Finish the local recording or transcription before removing this model.",
                },
                status=409,
            )
        if delete_state == "downloading":
            return web.json_response(
                {"message": "Cannot delete a model while it is downloading"},
                status=409,
            )

        if success:
            logger.info(f"Deleted ONNX model: {model_id}")
            await controller.broadcast(
                {
                    "type": "onnx_models_updated",
                    "modelId": model_id,
                }
            )
            return web.json_response(
                {
                    "success": True,
                    "message": "Model deleted",
                    "modelId": model_id,
                }
            )
        else:
            return web.json_response(
                {
                    "success": False,
                    "message": "Model not found in cache",
                    "modelId": model_id,
                },
                status=404,
            )

    except ValueError as e:
        return web.json_response({"message": str(e)}, status=400)
    except Exception as e:
        logger.exception(f"Failed to delete model {model_id}")
        return web.json_response({"message": str(e)}, status=500)


async def _progress_task_lifecycle(app: web.Application) -> AsyncIterator[None]:
    yield
    service = app[APP_ONNX_SERVICE]
    service.accepting_downloads = False
    scopes = tuple(service.progress_scopes)
    if scopes:
        results = await asyncio.gather(
            *(
                scope.close(
                    timeout_seconds=_PROGRESS_BROADCAST_DRAIN_SECONDS,
                    cancel=True,
                )
                for scope in scopes
            )
        )
        pending = sum(results)
        for scope in scopes:
            service.release_progress_scope(scope)
        if pending:
            logger.warning(
                "ONNX route cleanup left {} progress broadcast task(s) pending",
                pending,
            )


def register_onnx_routes(app: web.Application, *, controller: OnnxControllerPort) -> None:
    """Register the ONNX model domain without web_api closure coupling."""

    app[APP_ONNX_SERVICE] = OnnxRoutesService(controller=controller)
    app.cleanup_ctx.append(_progress_task_lifecycle)

    app.router.add_get("/api/onnx/models", list_models)
    app.router.add_get("/api/onnx/models/{model_id}", model_status)
    app.router.add_post("/api/onnx/download", download_model_route)
    app.router.add_delete("/api/onnx/models/{model_id}", delete_model_route)
