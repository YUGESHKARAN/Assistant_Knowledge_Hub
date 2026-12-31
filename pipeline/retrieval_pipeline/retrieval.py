"""Production RAG retrieval and Sarvam AI generation pipeline.

Preserves the exact input signatures of `retrieve` and `ask_ai` and the exact
`AIResponse` output dictionary structure while migrating the LLM layer to the
native `sarvamai` SDK with strict JSON schema output, deterministic post/video
hydration, LangSmith tracing, structured logging, retries, and safe fallbacks.
"""

import copy
import logging
import random
import re
import threading
import time
from typing import Any, Dict, List, Literal, Optional, Sequence
from urllib.parse import urlparse

import httpx
from langsmith import traceable
from pydantic import BaseModel, Field, ValidationError
from sarvamai import SarvamAI
from sarvamai.core.api_error import ApiError

from pipeline.ingestion_pipeline.embedder import generate_embedding
from utility.config import (
    LLM_MODEL,
    SARVAM_API_KEY,
    SARVAM_MAX_RETRIES,
    SARVAM_MAX_TOKENS,
    SARVAM_REASONING_EFFORT,
    SARVAM_TEMPERATURE,
    SARVAM_TIMEOUT_SECONDS,
)
from utility.pinecone_client import index
from utility.schema import AIResponse, Link, SuggestedPost, Video

logger = logging.getLogger(__name__)

MAX_DESCRIPTION_LENGTH = 1500
MAX_SUGGESTIONS = 5
RETRYABLE_STATUS_CODES = frozenset({408, 409, 429})
YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"})
FALLBACK_MESSAGE = "Sorry, I couldn't generate a response right now. Please try again."
NOT_FOUND_MESSAGE = "I couldn't find this in the current posts."

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)

_client: Optional[SarvamAI] = None
_client_lock = threading.Lock()


class LLMOutput(BaseModel):
    """Compact structured schema requested from Sarvam.

    Full post and video metadata are deterministically hydrated from the
    tenant-scoped Pinecone documents so the model cannot fabricate links,
    titles, emails, or thumbnails.
    """

    type: Literal["text", "text_video", "post_suggestions"] = Field(
        description="One of: text, text_video, post_suggestions"
    )
    content: str = Field(
        description="Markdown answer grounded only in RAG context with a helpful tutor tone"
    )
    relevant_post_ids: List[str] = Field(
        default_factory=list,
        description="PostId values from RAG Context to recommend. Empty unless asked for recommendations.",
    )
    relevant_video_urls: List[str] = Field(
        default_factory=list,
        description="YouTube URLs from RAG Context links to recommend. Empty unless asked for videos.",
    )
    suggestions: List[str] = Field(
        default_factory=list,
        description="3-5 short follow-up questions (max 7 words each) grounded in the context.",
    )


def to_strict_json_schema(model_cls: type[BaseModel]) -> Dict[str, Any]:
    """Convert a Pydantic v2 model into a strict-mode-compatible JSON schema."""
    schema = copy.deepcopy(model_cls.model_json_schema())

    def _tighten(node: Any) -> None:
        if not isinstance(node, dict):
            return
        if node.get("type") == "object" or "properties" in node:
            props = node.get("properties", {})
            node["required"] = list(props.keys())
            node["additionalProperties"] = False
            for prop_schema in props.values():
                if isinstance(prop_schema, dict):
                    prop_schema.pop("default", None)
                    for sub in prop_schema.get("anyOf", []):
                        _tighten(sub)
                    _tighten(prop_schema)
        for defs_key in ("$defs", "definitions"):
            defs = node.get(defs_key)
            if isinstance(defs, dict):
                for def_schema in defs.values():
                    _tighten(def_schema)
        if "items" in node:
            _tighten(node["items"])

    _tighten(schema)
    return schema


RESPONSE_SCHEMA: Dict[str, Any] = {
    "name": "llm_output",
    "schema": to_strict_json_schema(LLMOutput),
    "strict": True,
}


def get_sarvam_client() -> SarvamAI:
    """Return a lazily initialized, thread-safe SarvamAI client singleton."""
    global _client
    if _client is not None:
        return _client

    with _client_lock:
        if _client is None:
            if not SARVAM_API_KEY:
                raise RuntimeError("SARVAM_API_KEY is not configured in the environment.")
            _client = SarvamAI(
                api_subscription_key=SARVAM_API_KEY,
                timeout=SARVAM_TIMEOUT_SECONDS,
            )
    return _client


def _dedupe_preserve_order(items: Sequence[str]) -> List[str]:
    seen = set()
    result: List[str] = []
    for item in items:
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _is_youtube_url(url: str) -> bool:
    if not url:
        return False
    candidate = url.strip()
    if not candidate.startswith(("http://", "https://")):
        return False
    try:
        host = (urlparse(candidate).hostname or "").lower()
    except ValueError:
        return False
    return host in YOUTUBE_HOSTS or host.endswith(".youtube.com")


def _parse_link(link: Any) -> Optional[Link]:
    """Normalize a Pinecone link entry ('Label: url' string or dict) into a Link."""
    if isinstance(link, dict):
        url = str(link.get("url", "")).strip()
        if not url:
            return None
        title = str(link.get("title", "")).strip() or "Link"
        return Link(title=title, url=url)

    if not isinstance(link, str):
        return None

    raw = link.strip()
    if not raw:
        return None

    if ": " in raw:
        label, url = raw.split(": ", 1)
        label = label.strip() or "Link"
        url = url.strip()
    else:
        label, url = "Link", raw

    if not url:
        return None
    return Link(title=label, url=url)


def detect_youtube_links(docs: Sequence[Dict[str, Any]]) -> List[Video]:
    """Extract unique YouTube Video objects from document link entries."""
    seen_urls = set()
    videos: List[Video] = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        default_title = doc.get("title") or "YouTube Video"
        for raw_link in doc.get("links") or []:
            parsed = _parse_link(raw_link)
            if not parsed or not _is_youtube_url(parsed.url):
                continue
            if parsed.url in seen_urls:
                continue
            seen_urls.add(parsed.url)
            title = default_title if parsed.title in {"Link", "YouTube"} else parsed.title
            videos.append(Video(title=title, url=parsed.url))
    return videos


def build_rag_context(docs: Sequence[Dict[str, Any]]) -> str:
    """Format retrieved Pinecone docs into prompt context text."""
    blocks: List[str] = []
    for d in docs:
        description = str(d.get("description", "") or "")
        if len(description) > MAX_DESCRIPTION_LENGTH:
            description = description[:MAX_DESCRIPTION_LENGTH] + "..."

        author_email = d.get("authoremail") or d.get("authorEmail") or ""
        blocks.append(
            f"""        Title: {d.get("title", "")}
        Description: {description}
        Links: {d.get("links") or []}
        Author: {d.get("authorName", "")}
        Email: {author_email}
        PostId: {d.get("_id", "")}
        Category: {d.get("category", "")}
        Profile: {d.get("profile", "")}
        Image: {d.get("image", "")}"""
        )
    return "\n\n".join(blocks)


def _strip_json_fences(raw: str) -> str:
    match = _CODE_FENCE_RE.match(raw)
    return match.group(1) if match else raw.strip()


def _is_retryable_api_error(exc: ApiError) -> bool:
    status = exc.status_code
    if status is None:
        return True
    return status in RETRYABLE_STATUS_CODES or status >= 500


def _compute_backoff(attempt: int) -> float:
    return min(0.5 * (2 ** attempt) + random.uniform(0.0, 0.25), 5.0)


def _fallback_response(content: str = FALLBACK_MESSAGE) -> Dict[str, Any]:
    return AIResponse(
        type="text",
        content=content,
        posts=None,
        videos=None,
        suggestions=[],
    ).model_dump()


def _hydrate_response(parsed: LLMOutput, docs: Sequence[Dict[str, Any]]) -> AIResponse:
    """Build a verified AIResponse strictly from retrieved tenant-scoped docs."""
    docs_by_id: Dict[str, Dict[str, Any]] = {
        str(d["_id"]): d for d in docs if d.get("_id")
    }
    videos_by_url: Dict[str, Video] = {v.url: v for v in detect_youtube_links(docs)}

    matched_posts: List[SuggestedPost] = []
    for pid in _dedupe_preserve_order(parsed.relevant_post_ids):
        doc = docs_by_id.get(pid)
        if not doc:
            logger.warning("Ignoring post ID not present in retrieved context: %s", pid)
            continue
        non_youtube_links: List[Link] = []
        for raw_link in doc.get("links") or []:
            link = _parse_link(raw_link)
            if link and not _is_youtube_url(link.url):
                non_youtube_links.append(link)
        matched_posts.append(
            SuggestedPost(
                postId=str(doc["_id"]),
                title=str(doc.get("title", "")),
                authorName=str(doc.get("authorName", "")),
                authorEmail=str(doc.get("authoremail") or doc.get("authorEmail") or ""),
                category=str(doc.get("category", "")),
                profile=str(doc.get("profile", "")),
                image=str(doc.get("image", "")),
                links=non_youtube_links,
            )
        )

    matched_videos: List[Video] = []
    for url in _dedupe_preserve_order(parsed.relevant_video_urls):
        video = videos_by_url.get(url)
        if not video:
            logger.warning("Ignoring video URL not present in retrieved context: %s", url)
            continue
        matched_videos.append(video)

    if matched_videos and matched_posts:
        derived_type: Literal["text", "text_video", "post_suggestions"] = (
            parsed.type if parsed.type in {"text_video", "post_suggestions"} else "post_suggestions"
        )
    elif matched_videos:
        derived_type = "text_video"
    elif matched_posts:
        derived_type = "post_suggestions"
    else:
        derived_type = "text"

    suggestions = _dedupe_preserve_order(parsed.suggestions)[:MAX_SUGGESTIONS]

    return AIResponse(
        type=derived_type,
        content=parsed.content.strip(),
        posts=matched_posts if derived_type == "post_suggestions" else None,
        videos=matched_videos if derived_type == "text_video" else None,
        suggestions=suggestions,
    )


@traceable(name="sarvam_chat_completion", run_type="llm")
def _call_sarvam_with_retry(
    system_message: str,
    user_message: str,
    *,
    tenant_id: str,
    current_post_id: str,
    category: str,
) -> Optional[LLMOutput]:
    """Call Sarvam chat completions with strict JSON schema, timeout, and retries.

    Returns a validated `LLMOutput`, or `None` when retries are exhausted or a
    non-retryable error occurs so the caller can return a safe fallback response.
    """
    try:
        client = get_sarvam_client()
    except RuntimeError:
        logger.critical(
            "Sarvam client initialization failed",
            extra={"tenant_id": tenant_id, "model": LLM_MODEL},
            exc_info=True,
        )
        return None

    max_attempts = max(1, SARVAM_MAX_RETRIES + 1)
    request_options = {
        "timeout_in_seconds": max(1, int(SARVAM_TIMEOUT_SECONDS)),
        "max_retries": 0,  # Retry loop below owns retries to avoid duplicate attempts.
        "additional_body_parameters": {
            "response_format": {
                "type": "json_schema",
                "json_schema": RESPONSE_SCHEMA,
            }
        },
    }

    for attempt in range(max_attempts):
        started = time.perf_counter()
        try:
            response = client.chat.completions(
                model=LLM_MODEL,
                messages=[
                    {"role": "system", "content": system_message},
                    {"role": "user", "content": user_message},
                ],
                reasoning_effort=SARVAM_REASONING_EFFORT,
                max_tokens=SARVAM_MAX_TOKENS,
                temperature=SARVAM_TEMPERATURE,
                request_options=request_options,
            )
            latency_ms = round((time.perf_counter() - started) * 1000, 1)

            choice = response.choices[0] if getattr(response, "choices", None) else None
            raw_content = getattr(getattr(choice, "message", None), "content", None)
            finish_reason = getattr(choice, "finish_reason", None)
            usage = getattr(response, "usage", None)

            if not raw_content or not str(raw_content).strip():
                raise ValueError(
                    f"Empty content from Sarvam (finish_reason={finish_reason}, usage={usage})"
                )

            cleaned_json = _strip_json_fences(str(raw_content))
            parsed = LLMOutput.model_validate_json(cleaned_json)

            logger.info(
                "Sarvam completion succeeded",
                extra={
                    "tenant_id": tenant_id,
                    "current_post_id": current_post_id,
                    "category": category,
                    "model": LLM_MODEL,
                    "attempt": attempt + 1,
                    "latency_ms": latency_ms,
                    "finish_reason": finish_reason,
                    "usage": usage.model_dump() if hasattr(usage, "model_dump") else str(usage),
                },
            )
            return parsed

        except ApiError as exc:
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
            retryable = _is_retryable_api_error(exc)
            logger.warning(
                "Sarvam API error (status=%s, retryable=%s, attempt=%d/%d, latency_ms=%.1f)",
                exc.status_code,
                retryable,
                attempt + 1,
                max_attempts,
                latency_ms,
            )
            if not retryable or attempt + 1 >= max_attempts:
                logger.error(
                    "Sarvam API request failed permanently (status=%s, tenant_id=%s, model=%s)",
                    exc.status_code,
                    tenant_id,
                    LLM_MODEL,
                )
                return None

        except (httpx.TimeoutException, httpx.TransportError) as exc:
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
            logger.warning(
                "Sarvam transport/timeout error (%s, attempt=%d/%d, latency_ms=%.1f)",
                type(exc).__name__,
                attempt + 1,
                max_attempts,
                latency_ms,
            )
            if attempt + 1 >= max_attempts:
                logger.error(
                    "Sarvam request exhausted retries after transport error (%s, tenant_id=%s)",
                    type(exc).__name__,
                    tenant_id,
                )
                return None

        except (ValidationError, ValueError) as exc:
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
            logger.warning(
                "Invalid or empty Sarvam output (%s: %s, attempt=%d/%d, latency_ms=%.1f)",
                type(exc).__name__,
                str(exc)[:300],
                attempt + 1,
                max_attempts,
                latency_ms,
            )
            if attempt + 1 >= max_attempts:
                logger.error(
                    "Sarvam output validation failed after all retries (tenant_id=%s, model=%s)",
                    tenant_id,
                    LLM_MODEL,
                )
                return None

        except Exception:
            logger.exception(
                "Unexpected error calling Sarvam (tenant_id=%s, model=%s)",
                tenant_id,
                LLM_MODEL,
            )
            return None

        delay = _compute_backoff(attempt)
        time.sleep(delay)

    return None


@traceable(name="pinecone_retrieve", run_type="retriever")
def retrieve(query: str, tenantId: str, current_post_id: str, category: str, top_k=3):
    embedding = generate_embedding(query)

    # 1. Semantic search scoped strictly to tenant and category
    res = index.query(
        vector=embedding,
        top_k=top_k,
        include_metadata=True,
        filter={
            "category": {"$eq": category},
            "tenantId": {"$eq": tenantId},
        },
    )

    docs = [
        {**(match.get("metadata") or {}), "_id": match["id"]}
        for match in (res.get("matches") or [])
    ]

    # 2. Always fetch current post explicitly when provided
    if current_post_id:
        current = index.fetch(ids=[current_post_id])
        vectors = current.get("vectors") if current else None
        current_entry = vectors.get(current_post_id) if vectors else None
        current_meta = (current_entry.get("metadata") or {}) if current_entry else {}

        # 3. Verify tenant isolation and shift current_post to index 0
        if current_meta and current_meta.get("tenantId") == tenantId:
            current_doc = {**current_meta, "_id": current_post_id}
            docs = [d for d in docs if d["_id"] != current_post_id]
            docs.insert(0, current_doc)

    return docs


@traceable(name="ask_ai", run_type="chain")
def ask_ai(query: str, current_post_id: str, category: str, tenantId: str, SYSTEM_PROMPT: str):
    docs = retrieve(query, tenantId, current_post_id, category)

    if not docs:
        logger.info(
            "No matching documents found for tenant=%s category=%s current_post_id=%s",
            tenantId,
            category,
            current_post_id,
        )
        return _fallback_response(content=NOT_FOUND_MESSAGE)

    rag_context = build_rag_context(docs)

    system_message = f"""{SYSTEM_PROMPT}
        OUTPUT FORMAT (MANDATORY):
        - Return ONLY a single valid JSON object matching the provided schema exactly.
        - Keep "content" formatted as high-quality Markdown. No prose before or after the JSON.
        - Never write "Related Posts", "Related Videos", or "Suggested Questions" sections inside "content".

        TYPE & GROUNDING CONSISTENCY (MANDATORY):
        - Only populate "relevant_post_ids" or "relevant_video_urls" when the user explicitly asks for recommendations, related content, or similar posts/videos.
        - Every ID in "relevant_post_ids" MUST exactly match a "PostId" in the RAG Context.
        - Every URL in "relevant_video_urls" MUST exactly match a YouTube URL in the RAG Context.
        - If "relevant_video_urls" is non-empty, set "type" to "text_video".
        - Else if "relevant_post_ids" is non-empty, set "type" to "post_suggestions".
        - Else set "type" to "text".
    """

    user_message = f"""Current Post ID:
{current_post_id}

RAG Context (array of posts with fields like title, description, PostId, links, etc):
{rag_context}

User Query:
{query}
"""

    parsed = _call_sarvam_with_retry(
        system_message=system_message,
        user_message=user_message,
        tenant_id=tenantId,
        current_post_id=current_post_id,
        category=category,
    )

    if parsed is None:
        return _fallback_response()

    response = _hydrate_response(parsed, docs)

    logger.info(
        "ask_ai completed",
        extra={
            "tenant_id": tenantId,
            "current_post_id": current_post_id,
            "category": category,
            "doc_count": len(docs),
            "derived_type": response.type,
            "post_count": len(response.posts or []),
            "video_count": len(response.videos or []),
            "suggestion_count": len(response.suggestions),
        },
    )

    return response.model_dump()
