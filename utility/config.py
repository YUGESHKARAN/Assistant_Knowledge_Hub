
import os
from dotenv import load_dotenv

load_dotenv()

PINECONE_API_KEY = os.getenv("PINECONE_API_KEY")
PINECONE_INDEX = os.getenv("PINECONE_INDEX")

SARVAM_API_KEY = os.getenv("SARVAM_API_KEY")

EMBED_MODEL = "text-embedding-3-small"
LLM_MODEL = os.getenv("LLM_MODEL", "sarvam-105b")

SARVAM_TIMEOUT_SECONDS = float(os.getenv("SARVAM_TIMEOUT_SECONDS", "30"))
SARVAM_MAX_RETRIES = int(os.getenv("SARVAM_MAX_RETRIES", "2"))
SARVAM_REASONING_EFFORT = os.getenv("SARVAM_REASONING_EFFORT", "low")
SARVAM_MAX_TOKENS = int(os.getenv("SARVAM_MAX_TOKENS", "1500"))
SARVAM_TEMPERATURE = float(os.getenv("SARVAM_TEMPERATURE", "0.4"))

def build_response(
    content: str,
    posts=None, 
    videos=None,
    suggestions=None,
    response_type="text"
):
    return {
        "content": content,
        "posts": posts,
        "videos": videos,
        "suggestions": suggestions or [],
        "type": response_type
    }

