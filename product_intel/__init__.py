"""Configurable Product Attribute Center (`product_intel`) for Product Hub."""

from product_intel.image_prep import PreparedImage, prepare_images, preprocess_image_bytes
from product_intel.model_client import (
    ChatCompletionResult,
    ModelClient,
    ModelClientError,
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
    "ModelClient",
    "ModelClientError",
    "ModelTruncationError",
    "PreparedImage",
    "ProductIntelService",
    "ProductIntelStore",
    "extract_json_from_text",
    "normalize_alias_key",
    "parse_attribute_value",
    "prepare_images",
    "preprocess_image_bytes",
    "run_tree_extraction",
    "slugify_code",
    "split_reasoning_and_content",
]
