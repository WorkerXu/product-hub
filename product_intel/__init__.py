"""Configurable Product Attribute Center (`product_intel`) for Product Hub."""

from product_intel.image_prep import PreparedImage, prepare_images, preprocess_image_bytes
from product_intel.llm_replay import (
    ENV_LLM_MODE,
    ENV_LLM_REPLAY_DB,
    LLMReplayStore,
    canonicalize_chat_request,
    compute_chat_request_hash,
)
from product_intel.mock_model import MockModelTransport, generate_mock_chat_response
from product_intel.model_client import (
    ChatCompletionResult,
    ModelClient,
    ModelClientError,
    ModelReplayMissError,
    ModelTruncationError,
    extract_json_from_text,
    split_reasoning_and_content,
)
from product_intel.parsers import normalize_alias_key, parse_attribute_value, slugify_code
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.tree_runner import run_tree_extraction

__all__ = [
    "ChatCompletionResult",
    "ENV_LLM_MODE",
    "ENV_LLM_REPLAY_DB",
    "LLMReplayStore",
    "MockModelTransport",
    "ModelClient",
    "ModelClientError",
    "ModelReplayMissError",
    "ModelTruncationError",
    "PreparedImage",
    "ProductIntelService",
    "ProductIntelStore",
    "canonicalize_chat_request",
    "compute_chat_request_hash",
    "extract_json_from_text",
    "generate_mock_chat_response",
    "normalize_alias_key",
    "parse_attribute_value",
    "prepare_images",
    "preprocess_image_bytes",
    "run_tree_extraction",
    "slugify_code",
    "split_reasoning_and_content",
]
