import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from core.mineru_ocr_adapter import MAX_RESPONSE_SUMMARY, MinerUOCREngine


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def healthy_response():
    return FakeResponse(200, {"status": "healthy", "version": "3.4.4"}, "healthy")


class MinerUOCREngineTests(unittest.TestCase):
    def setUp(self):
        self.image = Image.new("RGB", (8, 8), "white")

    def make_engine(self, root_dir=None, **overrides):
        return MinerUOCREngine(
            root_dir=root_dir or r"D:\Games\MinerU",
            health_timeout=0.01,
            health_poll_interval=0.001,
            **overrides,
        )

    @patch("core.mineru_ocr_adapter.subprocess.Popen")
    @patch("core.mineru_ocr_adapter.requests.post")
    @patch("core.mineru_ocr_adapter.requests.get")
    def test_reuses_healthy_service_and_returns_markdown(self, mock_get, mock_post, mock_popen):
        mock_get.return_value = healthy_response()
        mock_post.return_value = FakeResponse(
            200,
            {"results": {"page": {"md_content": "# 标题\n\n正文"}}},
            "ok",
        )

        engine = self.make_engine(auto_start=True)
        result = engine.ocr_image(self.image)

        self.assertEqual(result["text"], "# 标题\n\n正文")
        self.assertEqual(result["md_raw"], result["text"])
        self.assertEqual(result["engine"], "mineru")
        self.assertEqual(result["confidence"], 0.95)
        mock_popen.assert_not_called()
        files = mock_post.call_args.kwargs["files"]
        self.assertEqual(files["files"][0], "page.png")
        self.assertEqual(files["files"][2], "image/png")
        usage = engine.take_usage()
        self.assertEqual(usage[0]["status"], "ok")
        self.assertTrue(usage[0]["extra"]["local_engine"])
        self.assertFalse(usage[0]["extra"]["confidence_reported"])

    @patch("core.mineru_ocr_adapter.time.sleep")
    @patch("core.mineru_ocr_adapter.subprocess.Popen")
    @patch("core.mineru_ocr_adapter.requests.post")
    @patch("core.mineru_ocr_adapter.requests.get")
    def test_auto_starts_service_once(self, mock_get, mock_post, mock_popen, _mock_sleep):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "gpu_env.bat").write_text("set TEST=1", encoding="utf-8")
            executable = root / ".venv" / "Scripts" / "mineru-api.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"")

            mock_get.side_effect = [
                OSError("offline"),
                OSError("offline"),
                healthy_response(),
                healthy_response(),
            ]
            process = Mock()
            process.poll.return_value = None
            mock_popen.return_value = process
            mock_post.return_value = FakeResponse(
                200, {"results": {"page": {"md_content": "first"}}}, "ok"
            )
            engine = self.make_engine(root_dir=root, startup_timeout=1)

            self.assertEqual(engine.ocr_image(self.image)["text"], "first")
            mock_post.return_value = FakeResponse(
                200, {"results": {"page": {"md_content": "second"}}}, "ok"
            )
            self.assertEqual(engine.ocr_image(self.image)["text"], "second")
            mock_popen.assert_called_once()

    @patch("core.mineru_ocr_adapter.requests.post", side_effect=OSError("connection reset"))
    @patch("core.mineru_ocr_adapter.requests.get", return_value=healthy_response())
    def test_network_error_is_structured(self, _mock_get, _mock_post):
        engine = self.make_engine(auto_start=False)
        result = engine.ocr_image(self.image)
        self.assertEqual(result["error_type"], "network_error")
        self.assertEqual(result["engine"], "mineru")
        self.assertEqual(engine.take_usage()[0]["error_type"], "network_error")

    @patch("core.mineru_ocr_adapter.time.sleep")
    @patch("core.mineru_ocr_adapter.time.monotonic")
    @patch("core.mineru_ocr_adapter.subprocess.Popen")
    @patch("core.mineru_ocr_adapter.requests.get", side_effect=OSError("offline"))
    def test_startup_timeout_is_service_unavailable(
        self, _mock_get, mock_popen, mock_monotonic, _mock_sleep
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "gpu_env.bat").write_text("set TEST=1", encoding="utf-8")
            executable = root / ".venv" / "Scripts" / "mineru-api.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"")
            process = Mock()
            process.poll.return_value = None
            mock_popen.return_value = process
            mock_monotonic.side_effect = [0.0, 0.0, 2.0, 2.0]

            engine = self.make_engine(root_dir=root, startup_timeout=1)
            result = engine.ocr_image(self.image)

        self.assertEqual(result["error_type"], "service_unavailable")
        self.assertIn("timed out", result["error"])

    @patch("core.mineru_ocr_adapter.requests.get", return_value=healthy_response())
    def test_http_errors_are_classified(self, _mock_get):
        for status, expected in ((400, "bad_request"), (409, "server_error"), (500, "server_error")):
            with self.subTest(status=status):
                engine = self.make_engine(auto_start=False)
                with patch(
                    "core.mineru_ocr_adapter.requests.post",
                    return_value=FakeResponse(status, {"error": "specific failure"}, "x" * 500),
                ) as mock_post:
                    result = engine.ocr_image(self.image)
                self.assertEqual(result["error_type"], expected)
                self.assertEqual(result["error"], "specific failure")
                mock_post.assert_called_once()
                usage = engine.take_usage()[0]
                self.assertLessEqual(
                    len(usage["extra"]["response_summary"]), MAX_RESPONSE_SUMMARY
                )

    @patch("core.mineru_ocr_adapter.requests.get", return_value=healthy_response())
    @patch("core.mineru_ocr_adapter.requests.post")
    def test_missing_cuda_path_switches_to_pipeline_and_reuses_it(self, mock_post, _mock_get):
        mock_post.side_effect = [
            FakeResponse(
                409,
                {"error": "Can not find $env:CUDA_PATH", "message": "Task execution failed"},
                '"error":"Can not find $env:CUDA_PATH"',
            ),
            FakeResponse(200, {"results": {"page": {"md_content": "first"}}}, "ok"),
            FakeResponse(200, {"results": {"page": {"md_content": "second"}}}, "ok"),
        ]
        engine = self.make_engine(auto_start=False, backend="hybrid-engine")

        first = engine.ocr_image(self.image)
        second = engine.ocr_image(self.image)

        backends = [dict(call.kwargs["data"])["backend"] for call in mock_post.call_args_list]
        self.assertEqual(backends, ["hybrid-engine", "pipeline", "pipeline"])
        self.assertEqual(first["text"], "first")
        self.assertEqual(first["engine"], "mineru")
        self.assertEqual(first["effective_backend"], "pipeline")
        self.assertEqual(first["backend_fallback_from"], "hybrid-engine")
        self.assertEqual(first["backend_fallback_reason"], "missing_cuda_path")
        self.assertEqual(second["text"], "second")
        self.assertEqual(second["effective_backend"], "pipeline")

        usage = engine.take_usage()
        self.assertEqual([item["model"] for item in usage], ["pipeline", "pipeline"])
        self.assertEqual(usage[0]["extra"]["requested_backend"], "hybrid-engine")
        self.assertEqual(usage[0]["extra"]["effective_backend"], "pipeline")
        self.assertEqual(
            usage[0]["extra"]["backend_fallback_reason"], "missing_cuda_path"
        )

    @patch("core.mineru_ocr_adapter.requests.get", return_value=healthy_response())
    @patch("core.mineru_ocr_adapter.requests.post")
    def test_pipeline_retry_failure_preserves_backend_context(self, mock_post, _mock_get):
        mock_post.side_effect = [
            FakeResponse(
                409,
                {"error": "Can not find $env:CUDA_PATH"},
                '"error":"Can not find $env:CUDA_PATH"',
            ),
            FakeResponse(500, {"error": "pipeline failed"}, "pipeline failed"),
        ]
        engine = self.make_engine(auto_start=False, backend="hybrid-engine")

        result = engine.ocr_image(self.image)

        self.assertEqual(result["error_type"], "server_error")
        self.assertEqual(result["error"], "pipeline failed")
        self.assertEqual(result["effective_backend"], "pipeline")
        self.assertEqual(result["backend_fallback_from"], "hybrid-engine")
        self.assertEqual(result["backend_fallback_reason"], "missing_cuda_path")
        usage = engine.take_usage()[0]
        self.assertEqual(usage["model"], "pipeline")
        self.assertEqual(usage["status"], "error")

    @patch("core.mineru_ocr_adapter.requests.get", return_value=healthy_response())
    def test_invalid_and_empty_responses(self, _mock_get):
        cases = (
            (FakeResponse(200, ValueError("bad json"), "not json"), "invalid_response"),
            (FakeResponse(200, {"unexpected": {}}, "{}"), "invalid_response"),
            (FakeResponse(200, {"results": {"page": {"md_content": "  "}}}, "{}"), "empty_response"),
        )
        for response, expected in cases:
            with self.subTest(expected=expected):
                engine = self.make_engine(auto_start=False)
                with patch("core.mineru_ocr_adapter.requests.post", return_value=response):
                    result = engine.ocr_image(self.image)
                self.assertEqual(result["error_type"], expected)

    @patch("core.mineru_ocr_adapter.requests.get", side_effect=OSError("offline"))
    def test_disabled_auto_start_returns_service_unavailable(self, _mock_get):
        engine = self.make_engine(auto_start=False)
        result = engine.ocr_image(self.image)
        self.assertEqual(result["error_type"], "service_unavailable")

    def test_start_command_loads_gpu_environment_from_root_directory(self):
        engine = self.make_engine(root_dir=r"D:\Path With Spaces\MinerU")
        command = engine._start_command()
        self.assertEqual(command[:3], ["cmd.exe", "/d", "/c"])
        self.assertIn("call gpu_env.bat", command[3])
        self.assertIn(r".venv\Scripts\mineru-api.exe", command[3])
        self.assertIn("--host 127.0.0.1 --port 8000", command[3])
        self.assertNotIn('"127.0.0.1"', command[3])
        self.assertNotIn("/s", command)


if __name__ == "__main__":
    unittest.main()
