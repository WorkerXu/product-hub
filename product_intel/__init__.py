"""Configurable Product Attribute Center (`product_intel`) for Product Hub."""

from product_intel.image_prep import PreparedImage, prepare_images, preprocess_image_bytes
from product_intel.llm_replay import (
    ENV_LLM_MODE,
    ENV_LLM_REPLAY_DB,
    LLMReplayStore,
    RecordedResponse,
    canonicalize_chat_request,
    compute_chat_request_hash,
)
from product_intel.mock_model import MockModelTransport, generate_mock_chat_response
from product_intel.model_client import (
    ChatCompletionResult,
    ModelClient,
    ModelClientError,
    ModelHttpError,
    ModelJsonParseError,
    ModelReplayMissError,
    ModelSchemaError,
    ModelTimeoutError,
    ModelTruncationError,
    extract_json_from_text,
    parse_json_strict,
    split_reasoning_and_content,
)
from product_intel.parsers import normalize_alias_key, parse_attribute_value, slugify_code
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.tree_runner import run_tree_extraction
from product_intel.v4_engine import run_batch_v4, run_single_v4
from product_intel.v4_export import (
    export_v4_predictions_jsonl,
    result_to_prediction_record,
    validate_v4_prediction_record,
)
from product_intel.v4_profile import (
    CompiledV4Profile,
    V4ProfileValidationError,
    compile_v4_bundle,
    export_v4_snapshot_from_store,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
    load_v4_profile_from_store,
    validate_v4_bundle,
)

__all__ = [
    "ChatCompletionResult",
    "CompiledV4Profile",
    "ENV_LLM_MODE",
    "ENV_LLM_REPLAY_DB",
    "LLMReplayStore",
    "MockModelTransport",
    "ModelClient",
    "ModelClientError",
    "ModelHttpError",
    "ModelJsonParseError",
    "ModelReplayMissError",
    "ModelSchemaError",
    "ModelTimeoutError",
    "ModelTruncationError",
    "PreparedImage",
    "ProductIntelService",
    "ProductIntelStore",
    "RecordedResponse",
    "V4ProfileValidationError",
    "canonicalize_chat_request",
    "compile_v4_bundle",
    "compute_chat_request_hash",
    "export_v4_predictions_jsonl",
    "export_v4_snapshot_from_store",
    "extract_json_from_text",
    "generate_mock_chat_response",
    "import_v4_bundle_to_store",
    "load_v4_bundle_from_dir",
    "load_v4_profile_from_store",
    "normalize_alias_key",
    "parse_attribute_value",
    "parse_json_strict",
    "prepare_images",
    "preprocess_image_bytes",
    "result_to_prediction_record",
    "run_batch_v4",
    "run_single_v4",
    "run_tree_extraction",
    "slugify_code",
    "split_reasoning_and_content",
    "validate_v4_bundle",
    "validate_v4_prediction_record",
]
