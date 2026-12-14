import json
import math
import re
from pathlib import Path

SCHEMA = json.loads(Path(__file__).with_name("_conf_schema.json").read_text("utf-8"))
JSON_FIELDS = {"model_presets", "lora_presets", "lora_groups"}
LORA_FIELDS = {"alias", "version_id", "weight", "trigger_words"}
ALIASES = re.compile(r"[\w.-]{1,32}")
VERSION_ID = re.compile(r"[0-9]{1,32}")
ASPECT_RATIOS = SCHEMA["default_aspect_ratio"]["options"]


def read_settings(config, *, validate=True):
    data = {}
    for key, entry in SCHEMA.items():
        if key == "api_key":
            continue
        if entry["type"] == "object":
            value = config.get(key, {})
            if not isinstance(value, dict):
                raise ValueError("视频配置必须为对象。")
            data[key] = {
                child: value.get(child, spec["default"])
                for child, spec in entry["items"].items()
            }
        else:
            value = config.get(key, entry["default"])
            if key in JSON_FIELDS and isinstance(value, str):
                try:
                    value = json.loads(value)
                except (ValueError, RecursionError):
                    raise ValueError(
                        f"{entry['description']}的 JSON 格式有误。"
                    ) from None
            data[key] = value
    if isinstance(data["lora_presets"], list):
        data["lora_presets"] = [
            {key: item[key] for key in LORA_FIELDS if key in item}
            if isinstance(item, dict)
            else item
            for item in data["lora_presets"]
        ]
    if validate:
        validate_settings(data)
    return data


def choice(value, options, label):
    if value not in options:
        raise ValueError(f"{label}超出允许的选项。")


def number(value, low, high, label, *, whole=False):
    kinds = (int,) if whole else (int, float)
    if type(value) not in kinds or not low <= value <= high:
        raise ValueError(
            f"{label}必须为 {low} 到 {high} 之间的{'整数' if whole else '数值'}。"
        )
    return value


def valid_alias(value):
    return isinstance(value, str) and ALIASES.fullmatch(value) is not None


def valid_id(value):
    return isinstance(value, str) and VERSION_ID.fullmatch(value) is not None


def text_field(value, max_length, label):
    if not isinstance(value, str) or len(value) > max_length:
        raise ValueError(f"{label}必须为不超过 {max_length} 字符的文本。")


def validate_settings(data):
    models = data["model_presets"]
    if (
        not isinstance(models, dict)
        or len(models) > 100
        or any(
            not valid_alias(alias) or not valid_id(version)
            for alias, version in models.items()
        )
    ):
        raise ValueError("模型预设最多 100 项，每项须包含有效别名与纯数字版本 ID。")
    if data["default_model"] != "" and not valid_id(data["default_model"]):
        raise ValueError("默认主模型须填写纯数字版本 ID。")

    loras = data["lora_presets"]
    if not isinstance(loras, list) or len(loras) > 100:
        raise ValueError("LoRA 预设须为最多 100 项的列表。")
    aliases = {}
    for item in loras:
        if (
            not isinstance(item, dict)
            or not valid_alias(item.get("alias"))
            or not valid_id(item.get("version_id"))
        ):
            raise ValueError("LoRA 预设须填写有效别名与纯数字版本 ID。")
        if item["alias"] in aliases:
            raise ValueError("LoRA 别名重复。")
        number(item.get("weight"), 0, 1, "LoRA 权重")
        text_field(item.get("trigger_words", ""), 1024, "LoRA 触发词")
        aliases[item["alias"]] = item["version_id"]

    groups = data["lora_groups"]
    if not isinstance(groups, dict) or len(groups) > 100:
        raise ValueError("LoRA 组合须为最多 100 项的对象。")
    for alias, members in groups.items():
        if not valid_alias(alias):
            raise ValueError(
                "LoRA 组合名须为 1 到 32 个字母、汉字、数字、点、下划线或连字符。"
            )
        validate_selection(members, aliases)
    validate_selection(data["default_loras"], aliases)

    choice(data["default_aspect_ratio"], ASPECT_RATIOS, "画幅")
    choice(data["default_size"], SCHEMA["default_size"]["options"], "分辨率档位")
    w = number(data["width"], 0, 10240, "宽度", whole=True)
    h = number(data["height"], 0, 10240, "高度", whole=True)
    if bool(w) != bool(h):
        raise ValueError("精确宽高必须同时设为正数，或同时设为 0。")
    if type(data["batch_size"]) is not int or data["batch_size"] not in (1, 4):
        raise ValueError("图片张数只支持 1 或 4。")
    text_field(data["cost_unit_name"], 12, "点数单位")
    if type(data["show_cost"]) is not bool:
        raise ValueError("点数开关必须为布尔值。")

    video = data["video"]
    for key in ("model", "mode", "audio_language", "delivery"):
        spec = SCHEMA["video"]["items"][key]
        choice(video[key], spec["options"], spec["description"])
    if video["mode"] == "professional" and video["model"] != "tbkv1.0.1":
        raise ValueError("professional 模式需要 tbkv1.0.1。")
    number(video["duration"], 5, 15, "视频时长", whole=True)
    for key in ("generate_audio", "mixed_message"):
        if type(video[key]) is not bool:
            raise ValueError("视频开关必须为布尔值。")
    number(data["poll_interval"], 1.5, 30, "图片轮询间隔")
    number(data["video_poll_interval"], 1.5, 30, "视频轮询间隔")
    number(data["task_timeout"], 30, 3600, "轮询超时", whole=True)
    number(data["max_concurrent"], 1, 10, "并发任务数", whole=True)
    number(data["max_queue"], 0, 100, "本地队列容量", whole=True)


def validate_selection(members, aliases):
    if (
        not isinstance(members, list)
        or len(members) > 15
        or any(not isinstance(alias, str) or alias not in aliases for alias in members)
    ):
        raise ValueError("默认 LoRA 和组合只能引用已配置的别名，单组最多 15 个。")
    if len({aliases[alias] for alias in members}) != len(members):
        raise ValueError("同一项配置中不能重复使用一个 LoRA 版本。")


def parse_image_command(text, settings):
    # 原样保留提示词的空格与标点。仅解析末尾选项，独立的 -- 可结束选项解析。
    text, marker, literal = text.partition(" -- ")
    suffix = re.search(r"\s+--(?:model|lora|preset|ar)(?=\s|$)", text)
    options = {}
    if suffix is not None:
        for match in re.split(r"\s+(?=--)", text[suffix.start() :].strip()):
            name, *value = match.split()
            if (
                name not in ("--model", "--lora", "--preset", "--ar")
                or len(value) != 1
                or name in options
            ):
                raise ValueError(
                    "选项格式有误。可用 --model、--lora、--preset、--ar，每项填写一个值。"
                )
            options[name] = value[0]
        text = text[: suffix.start()]
    prompt = (f"{text} {literal}" if marker else text).strip()
    if not prompt or len(prompt) > 10000:
        raise ValueError("请填写提示词，长度为 1 到 10000 字符。")

    alias = options.get("--model")
    if alias is not None and alias not in settings["model_presets"]:
        raise ValueError("找不到该模型别名，请使用 /pixmodels 查看。")
    model = settings["model_presets"][alias] if alias else settings["default_model"]
    if not model:
        raise ValueError(
            "请先在 AstrBot WebUI 设置默认主模型，或通过 --model 选择模型。"
        )
    payload = {
        "modelVersionId": model,
        "prompt": prompt,
        "batchSize": settings["batch_size"],
    }
    ratio = options.get("--ar")
    if ratio is None and settings["width"]:
        payload.update(width=settings["width"], height=settings["height"])
    else:
        ratio = ratio or settings["default_aspect_ratio"]
        choice(ratio, ASPECT_RATIOS, "画幅")
        payload.update(aspectRatio=ratio, size=settings["default_size"])

    selection = settings["default_loras"]
    group = options.get("--preset")
    if group is not None:
        if group not in settings["lora_groups"]:
            raise ValueError("找不到该 LoRA 组合，请使用 /pixloras 查看。")
        selection = settings["lora_groups"][group]
    if "--lora" in options and group is not None:
        raise ValueError("--lora 和 --preset 请任选其一。")

    presets = {item["alias"]: item for item in settings["lora_presets"]}
    if "--lora" in options:
        selection = [] if options["--lora"] == "none" else options["--lora"].split(",")
    used = set()
    loras = []
    for entry in selection:
        alias, separator, weight_text = entry.partition(":")
        lora = presets.get(alias)
        if lora is None:
            raise ValueError("找不到该 LoRA，请使用 /pixloras 查看。")
        version = lora["version_id"]
        if version in used or len(used) >= 15:
            raise ValueError("每次最多使用 15 个不同的 LoRA 版本。")
        weight = lora["weight"]
        if separator:
            try:
                weight = float(weight_text)
            except ValueError:
                raise ValueError("LoRA 权重须填数字。") from None
            if not math.isfinite(weight):
                raise ValueError("LoRA 权重须填有限数值。")
            number(weight, 0, 1, "LoRA 权重")
        item = {"modelId": version, "weight": weight}
        trigger = lora.get("trigger_words", "").strip()
        if trigger:
            item["triggerWords"] = trigger
        loras.append(item)
        used.add(version)
    if loras:
        payload["loras"] = loras
    return payload
