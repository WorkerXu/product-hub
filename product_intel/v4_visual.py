"""One strict 9B request for the missing, image-enabled slots of a V4 branch."""

import json

from .model_client import ModelSchemaError
from .replay_bundle import logical_call_scope


def _object(properties):
    return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)


def build_visual_request(attrs, min_box_px):
    slots, rules = {}, {}
    for attr in attrs:
        code = attr["code"]
        text_only = (attr.get("parseConfig") or {}).get("textOnly")
        if text_only or attr.get("imagePolicy") != "on_missing" or code in slots:
            raise ValueError(f"Invalid visual slot: {code}")
        config = attr["imageConfig"]
        fields = config["visualSchema"]["properties"]
        value = config["valueField"]
        if config["abstainToken"] not in fields[value]["enum"]:
            raise ValueError(f"Missing visual abstention for {code}")
        rules[code] = dict(
            target=config["targetRegion"],
            region=config["regionDescription"],
            boundary=config.get("contrastBoundary"),
            rule=config.get("visualPrompt"),
            observations=fields,
            abstain=config["abstainToken"],
        )
        slots[code] = _object(
            dict(
                observation={"type": "string"},
                bbox={
                    "anyOf": [
                        {"type": "null"},
                        {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
                    ]
                },
                visible={"type": "boolean"},
                confused={"type": "boolean"},
                **fields,
            )
        )
    if not slots:
        raise ValueError("No missing visual slots")
    prompt = (
        "只观察图中唯一出售的主物，忽略背景、文字和反光。逐槽给出简短观察 observation、"
        "目标框 bbox（左上右下四个 0 到 1000 的整数，无法定位填 null）、目标是否清晰可见 visible、"
        "是否有多物或混淆 confused，并按 observations 的枚举作答。"
        f"遮挡、混淆、目标不清或目标框短边不足 {min_box_px} 像素时选该槽的 abstain。"
        "严格按 JSON Schema 一次输出全部槽，只输出 JSON 对象，禁止 Markdown 和代码围栏。\n"
        + json.dumps(rules, ensure_ascii=False, separators=(",", ":"))
    )
    schema = dict(name="v4_visual_joint_extraction", strict=True, schema=_object(slots))
    return prompt, dict(type="json_schema", json_schema=schema)


async def extract_visual(client, image, attrs, pixels, *, max_tokens, before_send):
    """Keep valid abstentions distinct from malformed model responses."""
    threshold = pixels["minTargetBoxShortEdgePx"]
    prompt, schema = build_visual_request(attrs, threshold)
    with logical_call_scope("v4.visual"):
        reply = await client.chat_completion(
            static_system_prompt=prompt,
            user_content=[
                {"type": "image_url", "image_url": {"url": image.dataUrl}},
                {"type": "text", "text": "按给定白名单一次判读全部槽。"},
            ],
            tier="default",
            thinking=False,
            expect_json=True,
            strict_mode=True,
            response_format=schema,
            required_json_keys=[a["code"] for a in attrs],
            temperature_override=0,
            max_completion_tokens_override=max_tokens,
            retry_on_truncation=False,
            before_send=before_send,
        )
    width, height = image.processedSize
    values = {}
    for attr in attrs:
        code, config = attr["code"], attr["imageConfig"]
        slot = reply.parsedJson[code]
        box = slot["bbox"]
        if box is not None and (len(box) != 4 or not all(0 <= x <= 1000 for x in box)):
            error = ModelSchemaError(f"Invalid normalized box for {code}")
            error.status_code = 200
            raise error
        value = slot[config["valueField"]]
        if (
            not box
            or not slot["visible"]
            or slot["confused"]
            or not slot["observation"].strip()
            or value in config.get("abstainTokens", [config["abstainToken"]])
            or min((box[2] - box[0]) * width, (box[3] - box[1]) * height) < threshold * 1000
        ):
            value = None
        values[code] = value
    return values
