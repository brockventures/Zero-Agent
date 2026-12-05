#!/usr/bin/env python3
"""Unit tests for tools/local_gpu.py (RFC 5737 documentation IPs only)."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_gpu


class TestLocalGpu(unittest.TestCase):
    def test_resolve_endpoints_from_env(self) -> None:
        env = {"LOCAL_GPU_HOST": "198.51.100.42"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(local_gpu, "_load_secrets_env", return_value={}),
        ):
            lm_url, comfy_url = local_gpu.resolve_endpoints()
        self.assertEqual(lm_url, "http://198.51.100.42:1234")
        self.assertEqual(comfy_url, "http://198.51.100.42:8188")

    def test_resolve_endpoints_explicit_urls(self) -> None:
        env = {
            "LM_STUDIO_URL": "http://203.0.113.10:5000/",
            "COMFYUI_URL": "http://203.0.113.10:9000/",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(local_gpu, "_load_secrets_env", return_value={}),
        ):
            lm_url, comfy_url = local_gpu.resolve_endpoints()
        self.assertEqual(lm_url, "http://203.0.113.10:5000")
        self.assertEqual(comfy_url, "http://203.0.113.10:9000")

    def test_resolve_model_id_fuzzy_alias(self) -> None:
        fake_models = {
            "data": [
                {"id": "qwen3.5-9b"},
                {"id": "gemma-4-e4b-it-ultra-uncensored-heretic"},
            ]
        }
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(local_gpu, "_load_secrets_env", return_value={}),
            mock.patch.object(local_gpu, "_http_json", return_value=(200, fake_models)),
        ):
            resolved = local_gpu.resolve_model_id("http://198.51.100.42:1234", "uncensored")
        self.assertEqual(resolved, "gemma-4-e4b-it-ultra-uncensored-heretic")

    def test_ensure_lm_model_loaded_evicts_other_model(self) -> None:
        calls: list[tuple[str, str, dict | None]] = []

        def fake_http(url, method="GET", payload=None, timeout=10.0):
            calls.append((method, url, payload))
            if url.endswith("/api/v0/models"):
                return 200, {"data": [{"id": "qwen3.5-9b", "state": "loaded"}]}
            return 200, {"status": "ok"}

        with mock.patch.object(local_gpu, "_http_json", side_effect=fake_http):
            ok = local_gpu.ensure_lm_model_loaded(
                "http://198.51.100.42:1234", "qwen3.6-35b-a3b", context_length=8192
            )

        self.assertTrue(ok)
        self.assertTrue(
            any(u.endswith("/api/v1/models/unload") and p == {"instance_id": "qwen3.5-9b"} for _, u, p in calls)
        )
        self.assertTrue(
            any(
                u.endswith("/api/v1/models/load")
                and p is not None
                and p["model"] == "qwen3.6-35b-a3b"
                and p["flash_attention"] is True
                and p["context_length"] == 8192
                for _, u, p in calls
            )
        )

    def test_build_z_image_turbo_workflow(self) -> None:
        wf = local_gpu._build_z_image_turbo_workflow(
            prompt="a neon sign",
            negative="blurry",
            unet_name="z-image-turbo-Q4_K_M.gguf",
            clip_name="qwen_3_4b_fp8_mixed.safetensors",
            vae_name="ae.safetensors",
            width=1024,
            height=768,
            steps=9,
            cfg=1.0,
            seed=12345,
        )
        self.assertEqual(wf["9"]["class_type"], "UnetLoaderGGUF")
        self.assertEqual(wf["7"]["inputs"]["type"], "lumina2")
        self.assertEqual(wf["5"]["inputs"]["width"], 1024)
        self.assertEqual(wf["5"]["inputs"]["height"], 768)
        self.assertEqual(wf["10"]["inputs"]["seed"], 12345)

    def test_cmd_text_falls_back_to_reasoning_content(self) -> None:
        args = local_gpu.build_parser().parse_args(["text", "hello", "--model", "general", "--skip-handoff"])
        fake_resp = {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "reasoning_content": "fallback thought output",
                    }
                }
            ]
        }
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"LOCAL_GPU_HOST": "198.51.100.42"}, clear=True),
            mock.patch.object(local_gpu, "resolve_model_id", return_value="qwen3.5-9b"),
            mock.patch.object(local_gpu, "ensure_lm_model_loaded", return_value=True),
            mock.patch.object(local_gpu, "_http_json", return_value=(200, fake_resp)),
            contextlib.redirect_stdout(buf),
        ):
            rc = local_gpu.cmd_text(args)

        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "fallback thought output")

    def test_cmd_status_json(self) -> None:
        args = local_gpu.build_parser().parse_args(["status"])

        def fake_http(url, method="GET", payload=None, timeout=10.0):
            if ":1234/v1/models" in url:
                return 200, {"data": [{"id": "qwen3.5-9b"}]}
            if ":8188/system_stats" in url:
                return 200, {"devices": [{"name": "TestGPU", "vram_total": 8 * 1024**3, "vram_free": 7 * 1024**3}]}
            return 404, {}

        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"LOCAL_GPU_HOST": "198.51.100.42"}, clear=True),
            mock.patch.object(local_gpu, "_load_secrets_env", return_value={}),
            mock.patch.object(local_gpu, "_http_json", side_effect=fake_http),
            mock.patch.object(local_gpu, "get_local_vram_info", return_value=None),
            contextlib.redirect_stdout(buf),
        ):
            rc = local_gpu.cmd_status(args)

        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["lm_studio"]["online"])
        self.assertTrue(out["comfyui"]["online"])
        self.assertEqual(out["comfyui"]["gpu"]["vram_total_mb"], 8192)

    def test_build_user_content_text_only(self) -> None:
        self.assertEqual(local_gpu.build_user_content("hello"), "hello")
        self.assertEqual(local_gpu.build_user_content("hello", []), "hello")

    def test_encode_image_passthrough_urls(self) -> None:
        self.assertEqual(
            local_gpu.encode_image_input("https://example.com/a.png"),
            "https://example.com/a.png",
        )
        self.assertEqual(
            local_gpu.encode_image_input("data:image/png;base64,AAAA"),
            "data:image/png;base64,AAAA",
        )

    def test_encode_image_local_png_and_jpeg_magic(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        jpg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 16
        with TemporaryDirectory() as tmp:
            p_png = Path(tmp) / "shot.bin"
            p_jpg = Path(tmp) / "frame.jpg"
            p_png.write_bytes(png_bytes)
            p_jpg.write_bytes(jpg_bytes)

            parts = local_gpu.build_user_content("describe", [str(p_png), str(p_jpg)])
            self.assertIsInstance(parts, list)
            assert isinstance(parts, list)
            self.assertEqual(parts[0], {"type": "text", "text": "describe"})
            self.assertEqual(
                parts[1]["image_url"]["url"],
                f"data:image/png;base64,{base64.b64encode(png_bytes).decode('ascii')}",
            )
            self.assertEqual(
                parts[2]["image_url"]["url"],
                f"data:image/jpeg;base64,{base64.b64encode(jpg_bytes).decode('ascii')}",
            )

    def test_encode_image_missing_file_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            local_gpu.encode_image_input("/nonexistent/path/img.png")

    def test_cmd_text_sends_multimodal_payload(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x01\x02\x03\x04"
        with TemporaryDirectory() as tmp:
            img = Path(tmp) / "test.png"
            img.write_bytes(png_bytes)
            parser = local_gpu.build_parser()
            args = parser.parse_args(
                ["text", "what is this?", "--model", "vision", "--image", str(img), "--skip-handoff"]
            )
            captured: dict = {}

            def fake_http_json(url: str, method: str = "GET", payload=None, timeout: float = 10.0):
                if url.endswith("/v1/chat/completions"):
                    captured["payload"] = payload
                    return 200, {"choices": [{"message": {"content": "a red square"}}]}
                return 200, {"data": [{"id": "qwen3.5-9b", "state": "loaded"}]}

            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(local_gpu, "_load_secrets_env", return_value={}),
                mock.patch.object(
                    local_gpu,
                    "resolve_endpoints",
                    return_value=("http://198.51.100.42:1234", "http://198.51.100.42:8188"),
                ),
                mock.patch.object(local_gpu, "_http_json", side_effect=fake_http_json),
                contextlib.redirect_stdout(buf),
            ):
                rc = local_gpu.cmd_text(args)

            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), "a red square")
            self.assertEqual(captured["payload"]["model"], "qwen3.5-9b")
            user_msg = captured["payload"]["messages"][0]
            self.assertEqual(user_msg["role"], "user")
            self.assertIsInstance(user_msg["content"], list)
            self.assertEqual(user_msg["content"][0]["text"], "what is this?")
            self.assertTrue(user_msg["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))


if __name__ == "__main__":
    unittest.main()
