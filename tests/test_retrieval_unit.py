import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx

# Ensure placeholder env vars exist before importing utility modules (Pinecone init)
os.environ.setdefault("PINECONE_API_KEY", "test-pinecone-key")
os.environ.setdefault("PINECONE_INDEX", "test-index")
os.environ.setdefault("SARVAM_API_KEY", "test-sarvam-key")
os.environ.setdefault("LANGCHAIN_TRACING_V2", "false")

# Mock pinecone client initialization before importing retrieval module
fake_pinecone_mod = SimpleNamespace(index=MagicMock())
sys.modules.setdefault("utility.pinecone_client", fake_pinecone_mod)

from sarvamai.core.api_error import ApiError  # noqa: E402

from pipeline.retrieval_pipeline import retrieval  # noqa: E402
from utility.schema import AIResponse  # noqa: E402


SAMPLE_DOCS = [
    {
        "_id": "post-1",
        "tenantId": "tenant-a",
        "title": "RAG Basics",
        "description": "Introduction to retrieval augmented generation.",
        "authorName": "Alice",
        "authoremail": "alice@example.com",
        "category": "GenAI",
        "profile": "https://img/alice.png",
        "image": "https://img/rag.png",
        "links": [
            "Docs: https://example.com/rag-docs",
            "YouTube: https://youtu.be/abc123",
            "Blog: https://myyoutube-clone.com/post",
        ],
    },
    {
        "_id": "post-2",
        "tenantId": "tenant-a",
        "title": "Vector DB Tuning",
        "description": "How to tune Pinecone indexes.",
        "authorName": "Bob",
        "authoremail": "bob@example.com",
        "category": "GenAI",
        "profile": "https://img/bob.png",
        "image": "https://img/vec.png",
        "links": [
            "Guide: https://example.com/pinecone",
            "YouTube: https://www.youtube.com/watch?v=xyz789",
            "Duplicate: https://youtu.be/abc123",
        ],
    },
]


def _make_sarvam_response(content, finish_reason="stop", usage=None):
    message = SimpleNamespace(content=content)
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=usage)


class TestStrictSchemaAndHelpers(unittest.TestCase):
    def test_response_schema_is_strict(self):
        schema = retrieval.RESPONSE_SCHEMA["schema"]
        self.assertEqual(retrieval.RESPONSE_SCHEMA["strict"], True)
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(
            set(schema["required"]),
            {"type", "content", "relevant_post_ids", "relevant_video_urls", "suggestions"},
        )
        for prop in schema["properties"].values():
            self.assertNotIn("default", prop)
        # Ensure JSON-serializable for HTTP request body
        json.dumps(retrieval.RESPONSE_SCHEMA)

    def test_youtube_detection_no_false_positives_and_deduped(self):
        videos = retrieval.detect_youtube_links(SAMPLE_DOCS)
        self.assertEqual(
            [v.url for v in videos],
            ["https://youtu.be/abc123", "https://www.youtube.com/watch?v=xyz789"],
        )
        self.assertEqual(videos[0].title, "RAG Basics")

    def test_parse_link_formats(self):
        self.assertEqual(
            retrieval._parse_link("Docs: https://example.com/a").model_dump(),
            {"title": "Docs", "url": "https://example.com/a"},
        )
        self.assertEqual(
            retrieval._parse_link("https://example.com/bare").model_dump(),
            {"title": "Link", "url": "https://example.com/bare"},
        )
        self.assertEqual(
            retrieval._parse_link({"title": "Paper", "url": "https://arxiv.org/abs/1"}).model_dump(),
            {"title": "Paper", "url": "https://arxiv.org/abs/1"},
        )
        self.assertIsNone(retrieval._parse_link("   "))
        self.assertIsNone(retrieval._parse_link({"title": "NoURL"}))

    def test_strip_json_fences(self):
        fenced = '```json\n{"a": 1}\n```'
        self.assertEqual(retrieval._strip_json_fences(fenced), '{"a": 1}')
        self.assertEqual(retrieval._strip_json_fences('  {"a": 1}  '), '{"a": 1}')


class TestRetrieveTenantIsolation(unittest.TestCase):
    def test_retrieve_filters_tenant_and_moves_current_post_first(self):
        mock_index = MagicMock()
        mock_index.query.return_value = {
            "matches": [
                {"id": "post-2", "metadata": {**SAMPLE_DOCS[1]}},
                {"id": "post-1", "metadata": {**SAMPLE_DOCS[0]}},
            ]
        }
        mock_index.fetch.return_value = {
            "vectors": {
                "post-1": {"metadata": {**SAMPLE_DOCS[0]}},
            }
        }

        with patch.object(retrieval, "index", mock_index), patch.object(
            retrieval, "generate_embedding", return_value=[0.1, 0.2]
        ):
            docs = retrieval.retrieve("rag", "tenant-a", "post-1", "GenAI", top_k=3)

        mock_index.query.assert_called_once()
        self.assertEqual(
            mock_index.query.call_args.kwargs["filter"],
            {"category": {"$eq": "GenAI"}, "tenantId": {"$eq": "tenant-a"}},
        )
        self.assertEqual([d["_id"] for d in docs], ["post-1", "post-2"])

    def test_retrieve_blocks_cross_tenant_current_post(self):
        mock_index = MagicMock()
        mock_index.query.return_value = {
            "matches": [{"id": "post-2", "metadata": {**SAMPLE_DOCS[1]}}]
        }
        mock_index.fetch.return_value = {
            "vectors": {
                "foreign-post": {
                    "metadata": {**SAMPLE_DOCS[0], "_id": "foreign-post", "tenantId": "tenant-b"}
                }
            }
        }

        with patch.object(retrieval, "index", mock_index), patch.object(
            retrieval, "generate_embedding", return_value=[0.1, 0.2]
        ):
            docs = retrieval.retrieve("rag", "tenant-a", "foreign-post", "GenAI")

        self.assertEqual([d["_id"] for d in docs], ["post-2"])


class TestAskAIAndRetries(unittest.TestCase):
    def test_ask_ai_empty_docs_short_circuits(self):
        mock_client = MagicMock()
        with patch.object(retrieval, "retrieve", return_value=[]), patch.object(
            retrieval, "get_sarvam_client", return_value=mock_client
        ):
            result = retrieval.ask_ai("what is rag?", "missing", "GenAI", "tenant-a", "SYS")

        mock_client.chat.completions.assert_not_called()
        validated = AIResponse.model_validate(result)
        self.assertEqual(validated.type, "text")
        self.assertEqual(validated.content, retrieval.NOT_FOUND_MESSAGE)
        self.assertIsNone(validated.posts)
        self.assertIsNone(validated.videos)
        self.assertEqual(validated.suggestions, [])

    def test_ask_ai_post_suggestions_hydrated_and_hallucinations_dropped(self):
        payload = json.dumps(
            {
                "type": "post_suggestions",
                "content": "## Suggested Reading\nHere is a relevant guide.",
                "relevant_post_ids": ["post-2", "hallucinated-id", "post-2"],
                "relevant_video_urls": [],
                "suggestions": ["How to tune Pinecone?", "", "How to tune Pinecone?", "Q2?", "Q3?", "Q4?", "Q5?", "Q6?"],
            }
        )
        mock_client = MagicMock()
        mock_client.chat.completions.return_value = _make_sarvam_response(payload)

        with patch.object(retrieval, "retrieve", return_value=SAMPLE_DOCS), patch.object(
            retrieval, "get_sarvam_client", return_value=mock_client
        ):
            result = retrieval.ask_ai("suggest posts", "post-1", "GenAI", "tenant-a", "SYS")

        validated = AIResponse.model_validate(result)
        self.assertEqual(set(result.keys()), {"type", "content", "videos", "posts", "suggestions"})
        self.assertEqual(validated.type, "post_suggestions")
        self.assertIsNone(validated.videos)
        self.assertEqual(len(validated.posts), 1)
        self.assertEqual(validated.posts[0].postId, "post-2")
        self.assertEqual(validated.posts[0].authorEmail, "bob@example.com")
        # YouTube links excluded from SuggestedPost.links
        self.assertEqual([l.url for l in validated.posts[0].links], ["https://example.com/pinecone"])
        # Suggestions deduped, stripped, and capped at 5
        self.assertEqual(len(validated.suggestions), 5)

        call_kwargs = mock_client.chat.completions.call_args.kwargs
        self.assertEqual(call_kwargs["request_options"]["max_retries"], 0)
        self.assertEqual(
            call_kwargs["request_options"]["additional_body_parameters"]["response_format"]["type"],
            "json_schema",
        )

    def test_ask_ai_hallucinated_only_video_falls_back_to_text(self):
        payload = json.dumps(
            {
                "type": "text_video",
                "content": "Here is an overview.",
                "relevant_post_ids": [],
                "relevant_video_urls": ["https://youtu.be/fake"],
                "suggestions": ["Next step?"],
            }
        )
        mock_client = MagicMock()
        mock_client.chat.completions.return_value = _make_sarvam_response(payload)

        with patch.object(retrieval, "retrieve", return_value=SAMPLE_DOCS), patch.object(
            retrieval, "get_sarvam_client", return_value=mock_client
        ):
            result = retrieval.ask_ai("suggest videos", "post-1", "GenAI", "tenant-a", "SYS")

        validated = AIResponse.model_validate(result)
        self.assertEqual(validated.type, "text")
        self.assertIsNone(validated.videos)
        self.assertIsNone(validated.posts)

    def test_ask_ai_retries_transient_errors_and_succeeds(self):
        valid_payload = json.dumps(
            {
                "type": "text",
                "content": "RAG combines retrieval with generation.",
                "relevant_post_ids": [],
                "relevant_video_urls": [],
                "suggestions": ["What is embedding?"],
            }
        )
        mock_client = MagicMock()
        mock_client.chat.completions.side_effect = [
            ApiError(status_code=429, body="rate limited"),
            httpx.ReadTimeout("timeout"),
            _make_sarvam_response(valid_payload),
        ]

        with patch.object(retrieval, "retrieve", return_value=SAMPLE_DOCS), patch.object(
            retrieval, "get_sarvam_client", return_value=mock_client
        ), patch.object(retrieval, "SARVAM_MAX_RETRIES", 2), patch.object(
            retrieval.time, "sleep"
        ) as mock_sleep:
            result = retrieval.ask_ai("explain rag", "post-1", "GenAI", "tenant-a", "SYS")

        self.assertEqual(mock_client.chat.completions.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        self.assertEqual(result["type"], "text")
        self.assertEqual(result["content"], "RAG combines retrieval with generation.")

    def test_ask_ai_retries_empty_and_invalid_json_then_returns_fallback(self):
        mock_client = MagicMock()
        mock_client.chat.completions.side_effect = [
            _make_sarvam_response("", finish_reason="length"),
            _make_sarvam_response("not valid json"),
            _make_sarvam_response('{"type": "invalid"}'),
        ]

        with patch.object(retrieval, "retrieve", return_value=SAMPLE_DOCS), patch.object(
            retrieval, "get_sarvam_client", return_value=mock_client
        ), patch.object(retrieval, "SARVAM_MAX_RETRIES", 2), patch.object(
            retrieval.time, "sleep"
        ):
            result = retrieval.ask_ai("explain rag", "post-1", "GenAI", "tenant-a", "SYS")

        self.assertEqual(mock_client.chat.completions.call_count, 3)
        validated = AIResponse.model_validate(result)
        self.assertEqual(validated.type, "text")
        self.assertEqual(validated.content, retrieval.FALLBACK_MESSAGE)
        self.assertEqual(validated.suggestions, [])

    def test_ask_ai_does_not_retry_non_retryable_401(self):
        mock_client = MagicMock()
        mock_client.chat.completions.side_effect = ApiError(status_code=401, body="unauthorized")

        with patch.object(retrieval, "retrieve", return_value=SAMPLE_DOCS), patch.object(
            retrieval, "get_sarvam_client", return_value=mock_client
        ), patch.object(retrieval, "SARVAM_MAX_RETRIES", 2), patch.object(
            retrieval.time, "sleep"
        ) as mock_sleep:
            result = retrieval.ask_ai("explain rag", "post-1", "GenAI", "tenant-a", "SYS")

        self.assertEqual(mock_client.chat.completions.call_count, 1)
        mock_sleep.assert_not_called()
        self.assertEqual(result["content"], retrieval.FALLBACK_MESSAGE)

    def test_missing_api_key_returns_fallback(self):
        with patch.object(retrieval, "_client", None), patch.object(
            retrieval, "SARVAM_API_KEY", None
        ), patch.object(retrieval, "retrieve", return_value=SAMPLE_DOCS):
            result = retrieval.ask_ai("explain rag", "post-1", "GenAI", "tenant-a", "SYS")

        validated = AIResponse.model_validate(result)
        self.assertEqual(validated.type, "text")
        self.assertEqual(validated.content, retrieval.FALLBACK_MESSAGE)


if __name__ == "__main__":
    unittest.main()
