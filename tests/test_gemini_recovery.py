import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

from bot import author, config


class GeminiRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.post = self.enterContext(patch("requests.post"))
        self.sleep = self.enterContext(patch("bot.author.time.sleep"))
        self.enterContext(patch("bot.author.random.uniform", return_value=0))
        self.enterContext(patch.object(config, "GEMINI_API_KEYS", ["private-test-key"]))
        self.enterContext(patch.object(author, "_GEMINI_COOLDOWN", {}))
        self.log = self.enterContext(redirect_stdout(io.StringIO()))

    def test_overload_recovers_without_logging_secrets(self):
        busy = Mock(status_code=503, headers={"Retry-After": "8"})
        busy.json.return_value = {"error": {
            "message": "private-response", "details": [{"retryDelay": "9.5s"}],
        }}
        success = Mock(status_code=200)
        success.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "Notes"}]}}],
        }
        self.post.side_effect = [busy, success]

        self.assertEqual(author._author_gemini("system", "private-prompt"), "Notes")
        self.sleep.assert_called_once_with(10)
        first, retry = self.post.call_args_list
        self.assertEqual(first, retry)
        self.assertNotIn("private-test-key", first.args[0])
        self.assertEqual(first.kwargs["headers"]["x-goog-api-key"], "private-test-key")
        self.assertIn("503", self.log.getvalue())
        self.assertNotIn("private-", self.log.getvalue())

    def test_busy_budget_is_bounded_even_with_another_provider(self):
        self.post.return_value = Mock(status_code=503, headers={})
        self.post.return_value.json.side_effect = ValueError("gateway returned HTML")
        with (
            patch.object(author, "AUTHORING_PROVIDER", "gemini"),
            patch.object(config, "GROQ_API_KEY", "another-test-key"),
            patch.object(author, "_author_groq") as other_provider,
            self.assertRaises(author.GeminiBusy) as busy,
        ):
            author._author("system", "prompt")

        other_provider.assert_not_called()
        self.assertEqual(self.post.call_count, 5)
        self.assertEqual(self.sleep.call_args_list, [call(n) for n in (4, 8, 16, 32)])
        self.assertEqual(busy.exception.retry_after_seconds, 60)

    def test_long_retry_after_defers_immediately(self):
        self.post.return_value = Mock(status_code=503, headers={"Retry-After": "120"})
        self.post.return_value.json.return_value = {}
        with self.assertRaises(author.GeminiBusy) as busy:
            author._author_gemini("system", "prompt")
        self.assertEqual(busy.exception.retry_after_seconds, 120)
        self.post.assert_called_once()
        self.sleep.assert_not_called()


class RevisionRecoveryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = root / "transcript.txt"
        self.source.write_text("lecture", encoding="utf-8")
        self.sections = root / "sections"
        self.enterContext(patch.object(author, "AUTHORING_PROVIDER", "gemini"))
        self.enterContext(patch.object(author, "split_transcript", return_value=list("abcdef")))
        self.generate = self.enterContext(patch.object(author, "_author"))

    def render(self, usage):
        return author.author_refined_cheatsheet(
            self.source, duration_seconds=3600, cost_sink=usage, resume_dir=self.sections,
        )

    def test_retries_only_missing_section_and_counts_usage_once(self):
        def first_run(system, prompt, *, cost_sink, **kwargs):
            if "PART: 2/2" in prompt:
                raise author.GeminiBusy(60)
            cost_sink.update(tokens_in=11, tokens_out=3)
            return "First section"

        usage = {}
        self.generate.side_effect = first_run
        with self.assertRaises(author.GeminiBusy):
            self.render(usage)
        self.assertEqual(usage, {})

        def resume(system, prompt, *, cost_sink, **kwargs):
            self.assertIn("PART: 2/2", prompt)
            cost_sink.update(tokens_in=13, tokens_out=5)
            return "Second section"

        self.generate.reset_mock()
        self.generate.side_effect = resume
        result = self.render(usage)
        self.generate.assert_called_once()
        self.assertLess(result.index("First section"), result.index("Second section"))
        self.assertEqual(usage, {"tokens_in": 24, "tokens_out": 8})

    def test_invalid_section_is_replaced_without_regenerating_valid_section(self):
        self.generate.return_value = "Good section"
        self.render({})
        checkpoint = next(self.sections.glob("001-*.json"))
        for invalid in ("{", '{"index":1,"content":"bad","usage":{"tokens_in":"oops"}}'):
            with self.subTest(checkpoint=invalid):
                checkpoint.write_text(invalid, encoding="utf-8")
                self.generate.reset_mock()
                self.assertEqual(self.render({}).count("Good section"), 2)
                self.generate.assert_called_once()
                self.assertIn("PART: 2/2", self.generate.call_args.args[1])
                self.render({})
                self.generate.assert_called_once()
