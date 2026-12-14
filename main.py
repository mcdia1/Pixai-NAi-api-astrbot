import asyncio
import hashlib
import json
import re
import shutil
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from astrbot.api import AstrBotConfig, logger
from astrbot.api import message_components as Comp
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

try:
    from astrbot.api.web import error_response, json_response, request
except ImportError:  # 旧版 AstrBot 未提供 astrbot.api.web
    from quart import g, jsonify
    from quart import request as _q

    def json_response(data, status_code=200):
        return jsonify(data), status_code

    def error_response(message, status_code=400):
        # 旧版管理页 Bridge 使用 message 字段展示错误。
        return jsonify(
            {"status": "error", "message": message, "error": message}
        ), status_code

    class _Req:
        def __getattr__(self, name):
            return getattr(_q, name)

        @property
        def query(self):
            return _q.args

        @property
        def username(self):
            # 旧版 Dashboard 鉴权中间件把登录账号放在 Quart 的请求上下文。
            return getattr(g, "username", None)

        async def body(self):
            return await _q.get_data()

        async def json(self, default=None):
            data = await _q.get_json(silent=True)
            return data if data is not None else default

    request = _Req()

from .job_state import JobSlots, account_tag
from .pixai_client import TERMINAL, PixAIClient, PixAIError, TaskTimeout, completed_cost
from .settings import JSON_FIELDS, SCHEMA, parse_image_command, read_settings, valid_id

PLUGIN_NAME = "astrbot_plugin_pixai_gen"
ONEBOT = filter.PlatformAdapterType.AIOCQHTTP
FRAME_AGE = 8 * 3600
MEDIA_AGE = 3600
COMMAND_PREFIX = re.compile(r"^/?\S+\s*")


@dataclass
class Job:
    umo: str
    sender: str
    group: bool
    kind: str
    settings: dict = field(repr=False)
    key: str = field(repr=False)
    payload: dict = field(repr=False)
    source: str | None = field(default=None, repr=False)
    frame: str | None = field(default=None, repr=False)

    @property
    def owner(self):
        return self.umo, self.sender


class PixAIGen(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.client = PixAIClient()
        self.media_dir = None
        self.slots = None
        self.pending = deque()
        self.running = set()
        self.active_slots = set()
        self.active_media = set()
        self.frames = OrderedDict()
        self.maintenance = None
        self.closed = False
        self.version_cache = OrderedDict()
        for endpoint, handler, method in (
            ("settings", self.web_settings, "GET"),
            ("settings", self.web_save, "POST"),
            ("search", self.web_search, "GET"),
            ("validate", self.web_validate, "POST"),
        ):
            context.register_web_api(
                f"/{PLUGIN_NAME}/{endpoint}", handler, [method], f"PixAI {endpoint}"
            )

    async def initialize(self):
        try:
            data_dir = StarTools.get_data_dir(PLUGIN_NAME).resolve()
            self.media_dir = data_dir / "media"
            self.media_dir.mkdir(parents=True, exist_ok=True)
            self.slots = JobSlots(data_dir / "pending_tasks.json")
        except (OSError, RuntimeError, ValueError):
            logger.error("PixAI 插件无法读取数据目录或任务记录，生成暂不可用。")
        self.maintenance = asyncio.create_task(self._maintain())

    async def terminate(self):
        self.closed = True
        self.pending.clear()
        tasks = [*self.running]
        if self.maintenance is not None:
            tasks.append(self.maintenance)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.client.close()

    def _api_key(self):
        key = self.config.get("api_key", "")
        return key.strip() if isinstance(key, str) else ""

    def _dispatch(self):
        if self.closed or self.slots is None or not self.pending:
            return
        try:
            limit = read_settings(self.config)["max_concurrent"]
        except ValueError:
            limit = self.pending[0].settings["max_concurrent"]
        available = JobSlots.LIMIT - len(self.slots.entries) + len(self.active_slots)
        while self.pending and len(self.running) < min(limit, available):
            task = asyncio.create_task(self._run(self.pending.popleft()))
            self.running.add(task)
            task.add_done_callback(self._job_done)

    def _job_done(self, task):
        self.running.discard(task)
        self._dispatch()

    def _enqueue(self, job):
        if self.closed or self.slots is None:
            return "PixAI 插件暂不可用，请联系管理员检查数据目录或重新加载。"
        self._dispatch()
        available = JobSlots.LIMIT - len(self.slots.entries) + len(self.active_slots)
        busy = len(self.running) >= min(job.settings["max_concurrent"], available)
        if busy and len(self.pending) >= job.settings["max_queue"]:
            return "PixAI 本地等待队列已满，请稍后再试。"
        if len(self.slots.entries) >= JobSlots.LIMIT and not self.active_slots:
            return "PixAI 有 10 个未确认结束的任务，请稍后再试或联系管理员。"
        self.pending.append(job)
        self._dispatch()
        if busy:
            return f"已加入 PixAI 本地队列，当前等待 {len(self.pending)} 项。"
        return "已接收 PixAI 请求，结果会发送到当前会话。"

    def _new_job(self, event, kind):
        key = self._api_key()
        if (
            not key
            or not key.isascii()
            or any(ch.isspace() or ord(ch) < 33 or ord(ch) > 126 for ch in key)
        ):
            raise ValueError("请让管理员在 WebUI 插件配置中填写有效的 PixAI API Key。")
        # [待验证] 目标私聊路由由 AstrBot 平台和会话决定。保留真实 UMO，
        # 结果回到触发会话，群聊用 @ 指向触发者，不拼接其他 QQ 用户的 UMO。
        return Job(
            umo=event.unified_msg_origin,
            sender=str(event.get_sender_id()),
            group=bool(event.get_group_id()),
            kind=kind,
            settings=read_settings(self.config),
            key=key,
            payload={},
        )

    @filter.command("pixai")
    @filter.platform_adapter_type(ONEBOT)
    async def pixai(self, event: AstrMessageEvent):
        """文生图。可使用 --model、--lora、--preset、--ar。"""
        try:
            job = self._new_job(event, "image")
            text = COMMAND_PREFIX.sub("", event.message_str.strip(), count=1)
            job.payload = parse_image_command(text, job.settings)
            reply = self._enqueue(job)
        except ValueError as exc:
            reply = str(exc)
        yield event.plain_result(reply)

    @filter.command("pixvideo")
    @filter.platform_adapter_type(ONEBOT)
    async def pixvideo(self, event: AstrMessageEvent):
        """图生视频。附图、回复图片或使用同一会话中最近生成的首张图。"""
        try:
            job = self._new_job(event, "video")
            prompt = COMMAND_PREFIX.sub("", event.message_str.strip(), count=1).strip()
            if not prompt or len(prompt) > 10000:
                raise ValueError(
                    "用法 /pixvideo <提示词>，可附图、回复图片或复用上一次生成的图片。"
                )
            job.source = self._image_attachment(event.get_messages())
            if job.source is None:
                recent = self.frames.get(job.owner)
                if (
                    recent
                    and recent[0] > time.monotonic()
                    and recent[1] == account_tag(job.key)
                ):
                    job.frame = recent[2]
                else:
                    raise ValueError(
                        "请附上一张图、回复一条包含图片的消息，或先使用 /pixai 生成。"
                    )
            video = job.settings["video"]
            job.payload = {
                "prompt": prompt,
                "model": video["model"],
                "duration": video["duration"],
                "mode": video["mode"],
                "generateAudio": video["generate_audio"],
            }
            if video["generate_audio"] and video["audio_language"]:
                job.payload["audioLanguage"] = video["audio_language"]
            reply = self._enqueue(job)
        except ValueError as exc:
            reply = str(exc)
        yield event.plain_result(reply)

    @staticmethod
    def _image_attachment(components):
        images = [item for item in components if isinstance(item, Comp.Image)]
        if not images:
            for item in components:
                if isinstance(item, Comp.Reply) and item.chain:
                    images = [ref for ref in item.chain if isinstance(ref, Comp.Image)]
                    if images:
                        break
        if not images:
            return None
        for image in images:
            for url in (image.url, image.file):
                if isinstance(url, str) and url.startswith(("https://", "http://")):
                    return url
        raise ValueError(
            "协议端没有提供可下载的图片 URL，请重新附图或使用 /pixai 生成首帧。"
        )

    @filter.command("pixmodels")
    @filter.platform_adapter_type(ONEBOT)
    async def pixmodels(self, event: AstrMessageEvent):
        """列出配置中的主模型。"""
        try:
            settings = read_settings(self.config)
            default = settings["default_model"]
            items = settings["model_presets"]
            summary = [f"默认主模型 {default or '未配置'}"]
            summary.extend(
                f"{alias}  {version}{'（默认）' if version == default else ''}"
                for alias, version in items.items()
            )
            yield event.plain_result("\n".join(summary))
        except ValueError as exc:
            yield event.plain_result(str(exc))

    @filter.command("pixloras")
    @filter.platform_adapter_type(ONEBOT)
    async def pixloras(self, event: AstrMessageEvent):
        """列出配置中的 LoRA 与组合。"""
        try:
            settings = read_settings(self.config)
            summary = [
                "默认 LoRA " + ("、".join(settings["default_loras"]) or "无"),
                *[
                    f"{item['alias']}（{item['weight']:g}）"
                    for item in settings["lora_presets"]
                ],
                *[
                    f"组合 {alias}  {'、'.join(members) or '空'}"
                    for alias, members in settings["lora_groups"].items()
                ],
            ]
            yield event.plain_result("\n".join(summary))
        except ValueError as exc:
            yield event.plain_result(str(exc))

    @filter.command("pixstatus")
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.platform_adapter_type(ONEBOT)
    async def pixstatus(self, event: AstrMessageEvent):
        """管理员查看排队与远端名额。"""
        summary = [f"本地等待 {len(self.pending)} 项，处理中 {len(self.running)} 项。"]
        if self.slots is None:
            summary.append("任务记录不可用。")
        else:
            summary.append(
                f"已占用远端名额 {len(self.slots.entries)}/{JobSlots.LIMIT}。"
            )
            for token, item in self.slots.entries.items():
                if token not in self.active_slots:
                    summary.append(
                        f"{token}  "
                        + (f"任务 {item['task']}" if item["task"] else "提交结果未知")
                    )
        yield event.plain_result("\n".join(summary))

    @filter.command("pixrelease")
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.platform_adapter_type(ONEBOT)
    async def pixrelease(self, event: AstrMessageEvent, token: str):
        """在 PixAI 后台核实任务已结束或从未创建后，释放本地留存的任务名额。"""
        if (
            self.slots is None
            or token not in self.slots.entries
            or token in self.active_slots
        ):
            yield event.plain_result("未找到可释放的名额，请用 /pixstatus 查看。")
            return
        try:
            self.slots.change(token, None)
        except OSError:
            yield event.plain_result("任务记录写入失败。")
            return
        self._dispatch()
        yield event.plain_result("已释放本地名额。")

    async def _version(self, key, version):
        cache_key = account_tag(key), version
        now = time.monotonic()
        cached = self.version_cache.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]
        data = await self.client.get_version(key, version)
        self.version_cache[cache_key] = (now + 300, data)
        self.version_cache.move_to_end(cache_key)
        if len(self.version_cache) > 256:
            self.version_cache.popitem(last=False)
        return data

    async def _validate_image(self, key, payload):
        version = payload["modelVersionId"]
        if payload.get("loras"):
            base = (await self._version(key, version)).get("modelType")
            if not isinstance(base, str) or not base:
                raise PixAIError("PixAI 未提供主模型底模类型，无法校验 LoRA。")
            for lora in payload["loras"]:
                data = await self._version(key, lora["modelId"])
                lora_base = data.get("loraBaseModelType")
                if not lora_base:
                    raise PixAIError(
                        f"PixAI 未提供 LoRA 版本 {lora['modelId']} 的底模类型。"
                    )
                if lora_base != base:
                    raise PixAIError(
                        f"LoRA 版本 {lora['modelId']} 与当前主模型的底模不匹配。"
                    )
        if "width" in payload:
            await self.client.validate_size(
                key, version, payload["width"], payload["height"]
            )

    async def _run(self, job):
        started = time.monotonic()
        token = None
        task_id = None
        confirmed = None
        directory = self.media_dir / uuid4().hex
        keep = False
        self.active_media.add(directory)
        try:
            directory.mkdir()
            if job.kind == "image":
                await self._validate_image(job.key, job.payload)
            elif job.source:
                file, mime = await self.client.download(
                    job.source, directory / "first-frame"
                )
                job.payload["firstFrameMediaId"] = await self.client.upload_image(
                    job.key, file, mime
                )
                file.unlink(missing_ok=True)
            else:
                job.payload["firstFrameMediaId"] = job.frame

            token = self.slots.reserve(job.key)
            if token is None:
                raise PixAIError("PixAI 有 10 个未确认结束的任务，请稍后再试。")
            self.active_slots.add(token)
            try:
                task_id = await self.client.create(job.kind, job.key, job.payload)
            except PixAIError as exc:
                if not exc.ambiguous:
                    self.slots.change(token, None)
                    self.active_slots.discard(token)
                    raise
                raise PixAIError(
                    f"{exc} 提交结果未知。请先确认 PixAI 后台的任务记录。"
                ) from None
            self.slots.attach(token, task_id)
            # [待验证] 插件 Web API 受 Dashboard 鉴权约束，这里使用轮询。
            # [待验证] 仅实现 frame-video，未使用参考视频接口的未确认参数。
            interval = job.settings[
                "video_poll_interval" if job.kind == "video" else "poll_interval"
            ]
            confirmed = await self.client.wait_task(
                job.key, task_id, interval, job.settings["task_timeout"]
            )
            self.slots.change(token, None)
            self.active_slots.discard(token)
            if confirmed["status"] != "completed":
                reason = self._failure_reason(job, confirmed)
                await self._notice(job, reason + " 扣点及退款状态请以 PixAI 后台为准。")
                return

            elapsed = round(time.monotonic() - started)
            title = f"PixAI 生成完成，用时 {elapsed} 秒。" + self._cost_text(
                job, confirmed
            )
            outputs = confirmed.get("outputs")
            if not isinstance(outputs, dict):
                raise PixAIError("PixAI 未返回生成媒体。")
            if job.kind == "image":
                await self._deliver_images(job, outputs, directory, title)
            else:
                video_id = outputs.get("videoMediaId")
                if not isinstance(video_id, str) or not video_id:
                    raise PixAIError("PixAI 未返回视频 mediaId。")
                url = await self.client.video_url(job.key, video_id)
                path, _ = await self.client.download(
                    url, directory / "video", video=True, pixai_output=True
                )
                keep = job.settings["video"]["delivery"] == "shared_file"
                await self._deliver_video(job, title, url, path)
        except TaskTimeout as exc:
            await self._notice(job, f"{exc} 任务 ID {task_id}，可在 PixAI 后台查看。")
        except PixAIError as exc:
            if confirmed and confirmed["status"] == "completed":
                reason = f"PixAI 已生成，结果处理失败。{exc}" + self._cost_text(
                    job, confirmed
                )
            else:
                reason = str(exc)
            await self._notice(job, reason)
        except Exception as exc:  # noqa: BLE001
            # 异常原文可能包含提示词、媒体签名 URL 或请求头。
            logger.warning(f"PixAI 任务处理失败（{type(exc).__name__}）。")
            reason = "PixAI 插件处理失败，请联系管理员检查存储或 QQ 协议端。"
            if confirmed is not None:
                reason += self._cost_text(job, confirmed)
            await self._notice(job, reason)
        finally:
            self.active_slots.discard(token)
            self.active_media.discard(directory)
            if not keep:
                shutil.rmtree(directory, ignore_errors=True)

    @staticmethod
    def _failure_reason(job, task):
        failure = task.get("taskStatusMsgI18n")
        message = failure.get("defaultMessage") if isinstance(failure, dict) else None
        if isinstance(message, str):
            message = " ".join(message.split())
            prompt = " ".join(job.payload["prompt"].split())
            if (
                message
                and len(message) <= 180
                and job.key not in message
                and prompt.casefold() not in message.casefold()
                and not re.search(r"https?://|\[CQ:|\bBearer\b", message, re.IGNORECASE)
            ):
                return f"PixAI 任务{('取消' if task['status'] == 'cancelled' else '失败')}。{message}"
        return (
            "PixAI 任务已取消。"
            if task["status"] == "cancelled"
            else "PixAI 任务失败。"
        )

    @staticmethod
    def _cost_text(job, task):
        if not job.settings["show_cost"]:
            return ""
        cost = completed_cost(task)
        unit = job.settings["cost_unit_name"].strip() or "点"
        return (
            " PixAI 未返回本次点数。" if cost is None else f" 本次消耗 {cost} {unit}。"
        )

    async def _deliver_images(self, job, outputs, directory, title):
        media_ids = outputs.get("mediaIds")
        if isinstance(media_ids, list):
            frame = next(
                (
                    item
                    for item in media_ids
                    if isinstance(item, str) and 0 < len(item) <= 128
                ),
                None,
            )
            if frame:
                self.frames[job.owner] = (
                    time.monotonic() + FRAME_AGE,
                    account_tag(job.key),
                    frame,
                )
                self.frames.move_to_end(job.owner)
                if len(self.frames) > 512:
                    self.frames.popitem(last=False)
        urls = outputs.get("mediaUrls")
        if not isinstance(urls, list) or not urls:
            raise PixAIError("PixAI 未返回可下载的图片。")
        images = []
        total = len(urls[:4])
        for index, url in enumerate(urls[:4]):
            try:
                file, _ = await self.client.download(
                    url, directory / f"image-{index}", pixai_output=True
                )
            except PixAIError:
                if total == 1:
                    raise
            else:
                images.append(Comp.Image.fromFileSystem(str(file)))
        if not images:
            raise PixAIError("所有 PixAI 图片都下载失败。")
        expected = max(total, job.payload["batchSize"])
        if len(images) < expected:
            title += f" 已取得 {len(images)}/{expected} 张图片。"
        await self._send(job, title, images)

    async def _deliver_video(self, job, title, url, path: Path):
        video = job.settings["video"]
        component = (
            Comp.Video.fromFileSystem(str(path))
            if video["delivery"] == "shared_file"
            else Comp.Video.fromURL(url)
        )
        # [待验证] 视频混排由协议端实现。默认分发两条；启用混排后在显式发送
        # 异常时尝试分发。协议端若静默丢弃消息，插件无法从成功返回中识别。
        if video["mixed_message"]:
            try:
                await self._send(job, title, [component])
                return
            except Exception:  # noqa: BLE001
                logger.warning("PixAI 视频混排发送失败，尝试分别发送文字和视频。")
        await self._send(job, title)
        await self._send(job, components=[component])

    async def _send(self, job, text=None, components=()):
        chain = MessageChain()
        if text is not None:
            if job.group:
                chain.chain.append(Comp.At(qq=job.sender))
            chain.chain.append(Comp.Plain(text))
        chain.chain.extend(components)
        async with asyncio.timeout(45):
            if not await self.context.send_message(job.umo, chain):
                raise PixAIError("触发会话的 QQ 平台已不可用。")

    async def _notice(self, job, text):
        try:
            await self._send(job, text)
        except Exception:  # noqa: BLE001
            logger.warning("PixAI 未能向触发会话发送状态消息。")

    async def _maintain(self):
        while not self.closed:
            if self.slots is not None:
                key = self._api_key()
                tag = account_tag(key) if key else ""
                for token, entry in list(self.slots.entries.items()):
                    if (
                        token in self.active_slots
                        or entry["account"] != tag
                        or not entry["task"]
                    ):
                        continue
                    # 让正常任务优先，逐个复核超时或重载后仍占名额的任务。
                    try:
                        task = await self.client.get_task(key, entry["task"])
                        if task.get("status") in TERMINAL:
                            self.slots.change(token, None)
                            self._dispatch()
                    except (PixAIError, OSError):
                        continue
            if self.media_dir is not None:
                try:
                    self._purge_media()
                except OSError:
                    logger.warning("PixAI 未能清理过期媒体。")
            await asyncio.sleep(60)

    def _purge_media(self):
        threshold = time.time() - MEDIA_AGE
        for directory in self.media_dir.iterdir():
            if (
                directory not in self.active_media
                and not directory.is_symlink()
                and directory.is_dir()
                and re.fullmatch(r"[0-9a-f]{32}", directory.name)
                and directory.stat().st_mtime < threshold
            ):
                shutil.rmtree(directory, ignore_errors=True)

    def _web_authorized(self):
        # 扩展路由本身先经 Dashboard 鉴权。业务接口再核对宿主当前管理员账号。
        dashboard = self.context.get_config().get("dashboard", {})
        username = dashboard.get("username") if isinstance(dashboard, dict) else None
        return bool(username and request.username == username)

    def _public_config(self):
        return read_settings(self.config, validate=False)

    @staticmethod
    def _revision(data):
        return hashlib.sha256(
            json.dumps(data, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()

    async def web_settings(self):
        if not self._web_authorized():
            return error_response("需要 AstrBot Dashboard 管理权限。", status_code=403)
        try:
            data = self._public_config()
            return json_response(
                {
                    "settings": data,
                    "revision": self._revision(data),
                    "has_key": bool(self._api_key()),
                    "active": len(self.running),
                    "queued": len(self.pending),
                    "reserved": len(self.slots.entries) if self.slots else None,
                    "options": {
                        "ratios": SCHEMA["default_aspect_ratio"]["options"],
                        "sizes": SCHEMA["default_size"]["options"],
                    },
                }
            )
        except (ValueError, TypeError):
            return error_response(
                "插件配置无法读取，请在 AstrBot 的插件配置表单中修正。"
            )

    async def web_save(self):
        if not self._web_authorized():
            return error_response("需要 AstrBot Dashboard 管理权限。", status_code=403)
        if len(await request.body()) > 256 * 1024:
            return error_response("配置请求体过大。", status_code=413)
        payload = await request.json(default=None)
        if not isinstance(payload, dict) or not isinstance(
            payload.get("settings"), dict
        ):
            return error_response("缺少有效配置。")
        incoming = payload["settings"]
        expected_keys = SCHEMA.keys() - {"api_key"}
        if incoming.keys() != expected_keys:
            return error_response("配置字段不完整或包含未知项，请刷新页面。")
        try:
            data = read_settings(incoming)
            current = self._public_config()
            if payload.get("revision") != self._revision(current):
                return error_response(
                    "配置已在其他页面修改，请刷新后重试。", status_code=409
                )
            values = {
                key: json.dumps(value, ensure_ascii=False)
                if key in JSON_FIELDS
                else value
                for key, value in data.items()
            }
            old = {key: self.config.get(key) for key in values}
            # 一次同步提交小型配置，避免在修订号检查和保存之间让出事件循环。
            try:
                self.config.save_config(values)
            except OSError:
                self.config.update(old)
                return error_response("无法写入 AstrBot 插件配置。", status_code=500)
        except (ValueError, TypeError) as exc:
            return error_response(
                str(exc) if isinstance(exc, ValueError) else "配置格式有误。"
            )
        self._dispatch()
        return json_response({"revision": self._revision(data)})

    async def web_search(self):
        if not self._web_authorized():
            return error_response("需要 AstrBot Dashboard 管理权限。", status_code=403)
        keyword = request.query.get("keyword", "").strip()
        kind = request.query.get("kind", "MODEL")
        model = request.query.get("model", "")
        offset = request.query.get("offset", 0, type=int)
        if (
            not keyword
            or len(keyword) > 120
            or kind not in ("MODEL", "LORA")
            or not 0 <= offset <= 1000
        ):
            return error_response("请填写 1 到 120 字符的关键词和有效搜索类型。")
        try:
            key = self._api_key()
            base = ""
            if kind == "LORA" and model:
                if not valid_id(model):
                    return error_response("主模型版本 ID 格式有误。")
                base = (await self._version(key, model)).get("modelType")
                if not isinstance(base, str) or not base:
                    return error_response("PixAI 未提供该主模型的底模类型。")
            result = await self.client.search(key, kind, keyword, base, offset)
            entries = result.get("data")
            if not isinstance(entries, list):
                return error_response(
                    "PixAI 搜索结果缺少有效的 data 列表。", status_code=502
                )
            items = []
            for entry in entries[:10]:
                if not isinstance(entry, dict):
                    continue
                version = entry.get("latestAvailableVersionId")
                if not valid_id(version):
                    continue
                detail = entry.get("latestAvailableVersion")
                detail = (
                    detail
                    if isinstance(detail, dict) and detail.get("id") == version
                    else {}
                )
                lora_base = detail.get("loraBaseModelType")
                model_type = lora_base if kind == "LORA" else entry.get("type")
                title = entry.get("title")
                items.append(
                    {
                        "version_id": version,
                        "title": title[:160] if isinstance(title, str) else version,
                        "model_type": model_type[:80]
                        if isinstance(model_type, str)
                        else "",
                        "compatible": lora_base == base
                        if base and isinstance(lora_base, str)
                        else None,
                    }
                )
            return json_response(
                {
                    "items": items,
                    "has_more": result.get("hasMore") is True,
                    "base_type": base,
                }
            )
        except PixAIError as exc:
            return error_response(str(exc), status_code=502)

    async def web_validate(self):
        if not self._web_authorized():
            return error_response("需要 AstrBot Dashboard 管理权限。", status_code=403)
        if len(await request.body()) > 256 * 1024:
            return error_response("配置请求体过大。", status_code=413)
        payload = await request.json(default=None)
        if not isinstance(payload, dict) or not isinstance(
            payload.get("settings"), dict
        ):
            return error_response("缺少有效配置。")
        try:
            settings = read_settings(payload["settings"])
            model = settings["default_model"]
            if not model:
                return error_response("请先填写默认主模型版本 ID。")
            key = self._api_key()
            version = await self._version(key, model)
            base = version.get("modelType")
            generated = parse_image_command("validation", settings)
            await self._validate_image(key, generated)
            compatibility = {}
            for lora in settings["lora_presets"]:
                lora_base = (await self._version(key, lora["version_id"])).get(
                    "loraBaseModelType"
                )
                compatibility[lora["alias"]] = (
                    lora_base == base
                    if isinstance(base, str) and isinstance(lora_base, str)
                    else None
                )
            return json_response({"model_type": base, "compatibility": compatibility})
        except (ValueError, PixAIError) as exc:
            return error_response(str(exc))
