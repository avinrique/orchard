"""Ollama wrapper: server lifecycle, streaming chat with tools, embeddings.

Isolates every call into the Ollama python client so the rest of the app only
deals with plain dicts / numpy arrays.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from typing import Callable, Iterable

import numpy as np
from ollama import Client
from ollama._types import ResponseError


class OllamaError(RuntimeError):
    pass


class LLM:
    def __init__(self, config):
        self.cfg = config
        self.client = Client(host=config.host)
        self._served = False  # True if we started the server ourselves

    # ------------------------------------------------------------------
    # Server lifecycle
    # ------------------------------------------------------------------
    def is_up(self) -> bool:
        try:
            self.client.list()
            return True
        except Exception:
            return False

    def ensure_server(self, log: Callable[[str], None] | None = None) -> None:
        """Make sure an Ollama server is reachable, starting one if allowed."""
        if self.is_up():
            return
        if not self.cfg.auto_serve:
            raise OllamaError(
                "Ollama is not running. Start it with `ollama serve` "
                "or set auto_serve=true in ~/.the_term/config.json."
            )
        if shutil.which("ollama") is None:
            raise OllamaError("`ollama` binary not found on PATH.")
        if log:
            log("starting ollama serve …")
        # Detached background server; inherits no stdio so it survives our exit.
        # Export Metal/efficiency env so they take effect for the server we own.
        env = os.environ.copy()
        env["OLLAMA_FLASH_ATTENTION"] = "1" if self.cfg.flash_attention else "0"
        if self.cfg.flash_attention and self.cfg.kv_cache_type:
            env["OLLAMA_KV_CACHE_TYPE"] = self.cfg.kv_cache_type
        env.setdefault("OLLAMA_CONTEXT_LENGTH", str(self.cfg.num_ctx))
        try:
            subprocess.Popen(
                ["ollama", "serve"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
        except OSError as e:
            raise OllamaError(f"could not start `ollama serve`: {e}") from e
        self._served = True
        for _ in range(60):  # up to ~15s
            if self.is_up():
                return
            time.sleep(0.25)
        raise OllamaError("Ollama server did not become ready in time.")

    def installed_models(self) -> list[str]:
        try:
            resp = self.client.list()
        except Exception as e:  # pragma: no cover - network
            raise OllamaError(f"Could not list models: {e}") from e
        names: list[str] = []
        for m in getattr(resp, "models", None) or []:
            name = getattr(m, "model", None) or getattr(m, "name", None)
            if name:
                names.append(name)
        return names

    @staticmethod
    def _base(name: str) -> str:
        return name.split(":", 1)[0]

    def resolve_model(self, wanted: str, installed: list[str]) -> str | None:
        """Return an installed tag matching ``wanted`` (exact or by base name)."""
        if wanted in installed:
            return wanted
        wbase = self._base(wanted)
        for name in installed:
            if self._base(name) == wbase:
                return name
        return None

    # ------------------------------------------------------------------
    # Options / lifecycle
    # ------------------------------------------------------------------
    def _options(self) -> dict:
        return {
            "temperature": self.cfg.temperature,
            "num_ctx": self.cfg.num_ctx,
            "top_p": self.cfg.top_p,
            "top_k": self.cfg.top_k,
            "repeat_penalty": self.cfg.repeat_penalty,
            "num_predict": self.cfg.num_predict,
        }

    def call_keep_alive(self):
        """keep_alive to use on individual calls. When the user wants unload-each-
        turn (keep_alive="0"), we still keep the model warm DURING a turn (so the
        tool loop doesn't reload between iterations) — the agent unloads once the
        turn finishes. A configured duration is passed through as-is."""
        ka = self.cfg.keep_alive
        return "5m" if str(ka) in ("0", "0s") else ka

    def unload(self, model: str | None = None) -> None:
        """Ask Ollama to evict a model from memory now (keep_alive=0)."""
        target = model or self.cfg.chat_model
        try:
            self.client.generate(model=target, prompt="", keep_alive=0)
        except Exception:
            pass  # best-effort; unloading is an optimisation, never fatal

    # ------------------------------------------------------------------
    # Chat
    # ------------------------------------------------------------------
    def stream_chat(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        on_content: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
    ) -> dict:
        """Stream one assistant turn.

        Returns a normalised assistant message dict::

            {"role": "assistant", "content": str,
             "thinking": str | None,
             "tool_calls": [{"name": str, "arguments": dict}, ...]}
        """
        content_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_calls: list[dict] = []
        prompt_tokens = eval_tokens = 0
        try:
            stream = self.client.chat(
                model=self.cfg.chat_model,
                messages=messages,
                tools=tools or None,
                stream=True,
                options=self._options(),
                keep_alive=self.call_keep_alive(),
            )
            for chunk in stream:
                # the final chunk (done=True) carries the token counts
                if getattr(chunk, "prompt_eval_count", None):
                    prompt_tokens = chunk.prompt_eval_count
                if getattr(chunk, "eval_count", None):
                    eval_tokens = chunk.eval_count
                msg = chunk.message
                if msg is None:
                    continue
                if msg.content:
                    content_parts.append(msg.content)
                    if on_content:
                        on_content(msg.content)
                if getattr(msg, "thinking", None):
                    thinking_parts.append(msg.thinking)
                    if on_thinking:
                        on_thinking(msg.thinking)
                if msg.tool_calls:
                    for tc in msg.tool_calls:
                        tool_calls.append(
                            {
                                "name": tc.function.name,
                                "arguments": dict(tc.function.arguments or {}),
                            }
                        )
        except ResponseError as e:
            raise OllamaError(str(e)) from e
        except Exception as e:  # pragma: no cover - network
            raise OllamaError(f"chat failed: {e}") from e

        return {
            "role": "assistant",
            "prompt_tokens": prompt_tokens,
            "eval_tokens": eval_tokens,
            "content": "".join(content_parts),
            "thinking": "".join(thinking_parts) or None,
            "tool_calls": tool_calls,
        }

    def quick_chat(self, messages: list[dict], format: dict | None = None) -> str:
        """Non-streaming completion for internal calls (summaries, planning).

        Pass ``format`` (a JSON schema) to force structured JSON output.
        """
        try:
            resp = self.client.chat(
                model=self.cfg.chat_model,
                messages=messages,
                stream=False,
                format=format,
                options={"temperature": 0.1, "num_ctx": self.cfg.num_ctx,
                         "num_predict": self.cfg.num_predict},
                keep_alive=self.call_keep_alive(),
            )
        except Exception as e:  # pragma: no cover - network
            raise OllamaError(f"chat failed: {e}") from e
        return (resp.message.content or "").strip()

    # ------------------------------------------------------------------
    # Vision
    # ------------------------------------------------------------------
    def vision(self, image_path: str, prompt: str, model: str | None = None) -> str:
        """Describe/answer about an image using the vision model (unloads after).

        ``model`` overrides cfg.vision_model — used by OCR, where a
        transcription-strong VLM can be pinned separately (cfg.ocr_model).
        """
        try:
            resp = self.client.chat(
                model=model or self.cfg.vision_model,
                messages=[{"role": "user", "content": prompt, "images": [image_path]}],
                stream=False,
                options={"temperature": 0.2, "num_ctx": self.cfg.num_ctx},
                keep_alive=self.call_keep_alive(),
            )
        except Exception as e:  # pragma: no cover - network
            raise OllamaError(f"vision failed: {e}") from e
        return (resp.message.content or "").strip()

    # ------------------------------------------------------------------
    # Embeddings
    # ------------------------------------------------------------------
    def embed(self, texts: Iterable[str], keep_alive: str | float | None = None) -> np.ndarray:
        texts = list(texts)
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        if keep_alive is None:
            keep_alive = self.call_keep_alive()
        try:
            resp = self.client.embed(model=self.cfg.embed_model, input=texts,
                                     keep_alive=keep_alive)
        except Exception as e:  # pragma: no cover - network
            raise OllamaError(f"embed failed: {e}") from e
        arr = np.asarray(resp.embeddings, dtype=np.float32)
        # L2-normalise so a dot product is cosine similarity.
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return arr / norms
