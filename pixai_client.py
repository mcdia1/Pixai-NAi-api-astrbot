import asyncio
import ipaddress
import json
import math
from pathlib import Path
from urllib.parse import quote

import aiofiles
import aiohttp
from aiohttp.helpers import get_env_proxy_for_url
from yarl import URL

BASE_URL = "https://api.pixai.art/v2"
TERMINAL = ("completed", "failed", "cancelled")
RETRYABLE = {0, 408, 429, 500, 502, 503, 504}
IMAGE_LIMIT = 20 * 1024 * 1024
VIDEO_LIMIT = 100 * 1024 * 1024


class PixAIError(Exception):
    def __init__(self, message, *, status=0, ambiguous=False):
        super().__init__(message)
        self.status = status
        self.ambiguous = ambiguous


class TaskTimeout(PixAIError):
    pass


class PublicResolver(aiohttp.ThreadedResolver):
    async def resolve(self, host, port=0, family=0):
        addresses = await super().resolve(host, port, family)
        if not addresses or any(not public_ip(item["host"]) for item in addresses):
            raise OSError("non-public media host")
        return addresses


def public_ip(host):
    address = ipaddress.ip_address(host)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast and not address.is_reserved


def media_url(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise PixAIError("媒体地址缺失或格式有误。")
    try:
        target = URL(value, encoded=True)
        host = target.host
        if (
            not host
            or target.scheme not in ("http", "https")
            or target.port not in (80, 443)
            or target.user is not None
            or target.password is not None
        ):
            raise ValueError
        # aiohttp 对 IP 字面量不调用 resolver。
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not public_ip(host):
                raise ValueError
    except (ValueError, UnicodeError):
        raise PixAIError("媒体地址必须是可访问的公网 HTTP(S) 地址。") from None
    return target


def image_format(head):
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp", "image/webp"
    raise PixAIError("图片须为 PNG、JPEG 或 WebP。")


def dict_response(data):
    if not isinstance(data, dict):
        raise PixAIError("PixAI 返回的数据格式有误。")
    return data


def proxy_options(target):
    """使用 AstrBot 为 PixAI 请求配置的 HTTP 代理。"""
    try:
        proxy, auth = get_env_proxy_for_url(target)
    except LookupError:
        return {}
    return {"proxy": proxy, "proxy_auth": auth}


def response_id(data):
    value = dict_response(data).get("id")
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        raise PixAIError("PixAI 响应缺少有效 ID。")
    return value


def completed_cost(task):
    # [待验证] 只用 completed 的 paidQuota，包含合法的 0。失败扣点、退款、
    # 站内点数是否共享以及账户剩余点数没有可依赖的规则或 v2 查询接口。
    if task.get("status") != "completed":
        return None
    quota = task.get("paidQuota")
    if type(quota) is int and quota >= 0:
        return quota
    if type(quota) is float and math.isfinite(quota) and quota >= 0:
        return quota
    return None


def http_error(status, body):
    code = body.get("code") if isinstance(body, dict) else None
    raw_text = body.get("message") if isinstance(body, dict) else None
    # 点数和排队拒绝的 v2 错误码没有完整公开。仅对 HTTP 402 或明确的可读描述
    # 做映射，未知响应统一给 HTTP 状态，不转发服务器原文或请求数据。
    detail = raw_text.casefold() if isinstance(raw_text, str) else ""
    if status == 401:
        message = "PixAI 鉴权失败，请让管理员检查 API Key。"
    elif status == 402 or any(
        word in detail
        for word in (
            "insufficient credits",
            "not enough credits",
            "insufficient quota",
            "余额不足",
            "点数不足",
        )
    ):
        message = "PixAI 点数不足，请检查账户。"
    elif any(
        word in detail
        for word in ("queue is full", "queue full", "too many waiting", "排队已满")
    ) or (
        "waiting" in detail
        and "task" in detail
        and any(word in detail for word in ("limit", "maximum"))
    ):
        message = "PixAI 账号的等待队列已满，请稍后再试。"
    elif code == "LORA_NUM_EXCEEDED":
        message = "LoRA 数量超出 PixAI 套餐限制。"
    elif code == "IMAGE_SIZE_NOT_ALLOWED":
        message = "当前 PixAI 模型不支持这个尺寸。"
    elif code == "INVALID_REFERENCE_MEDIA":
        message = "PixAI 拒绝了首帧，请附上图片或重新生成一张图片。"
    elif status == 403:
        message = "PixAI 拒绝了此操作，请检查会员资格和模型权限。"
    elif status == 429:
        message = "PixAI 当前请求过多或队列已满，请稍后再试。"
    elif status in (400, 422):
        message = "PixAI 拒绝了输入，请检查提示词长度、模型和生成参数。"
    elif status == 404:
        message = "PixAI 未找到请求的任务、模型或媒体。"
    else:
        message = f"PixAI 请求失败（HTTP {status}）。"
    return PixAIError(
        message, status=status, ambiguous=status == 408 or status >= 500 or status < 400
    )


class PixAIClient:
    def __init__(self):
        self._session = None
        self._proxied_session = None
        self._resolver = None

    @property
    def session(self):
        if self._session is None:
            self._resolver = PublicResolver()
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(resolver=self._resolver, limit=24),
                timeout=aiohttp.ClientTimeout(total=25, connect=8),
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        return self._session

    async def close(self):
        if self._proxied_session is not None:
            await self._proxied_session.close()
        if self._session is not None:
            await self._session.close()
            await self._resolver.close()

    def _connection(self, target, *, allow_proxy):
        options = proxy_options(target) if allow_proxy else {}
        if not options:
            return self.session, {}
        # 管理员配置的代理可以部署在内网。独立连接池保证 QQ 附图仍只解析公网地址。
        if self._proxied_session is None:
            self._proxied_session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=24),
                timeout=aiohttp.ClientTimeout(total=25, connect=8),
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        return self._proxied_session, options

    async def _once(self, method, path, key, *, params=None, payload=None):
        # Authorization 限于 PixAI API 主机，外部媒体和预签名上传地址始终无 Key。
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        target = URL(BASE_URL + path)
        session, connection = self._connection(target, allow_proxy=True)
        try:
            async with session.request(
                method,
                target,
                headers=headers,
                json=payload,
                params=params,
                allow_redirects=False,
                **connection,
            ) as response:
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > 2 * 1024 * 1024:
                        break
                try:
                    data = json.loads(body) if len(body) <= 2 * 1024 * 1024 else None
                except (ValueError, UnicodeError, RecursionError):
                    data = None
                if not 200 <= response.status < 300:
                    raise http_error(response.status, data)
                if data is None:
                    raise PixAIError("PixAI 返回了无效的 JSON 响应。", ambiguous=True)
                return data
        except (aiohttp.ClientError, TimeoutError):
            raise PixAIError("连接 PixAI 失败或超时。", ambiguous=True) from None

    async def get(self, path, key, *, params=None):
        for attempt in range(3):
            try:
                return await self._once("GET", path, key, params=params)
            except PixAIError as exc:
                if exc.status not in RETRYABLE or attempt == 2:
                    raise
                await asyncio.sleep(1.5 * 2**attempt)

    async def create(self, kind, key, payload):
        path = "/image/create" if kind == "image" else "/frame-video/create"
        # 创建可能已扣点。文档没有提供幂等键，HTTP 超时、5xx 或异常响应均不重发。
        result = await self._once("POST", path, key, payload=payload)
        try:
            return response_id(result)
        except PixAIError as exc:
            raise PixAIError(str(exc), ambiguous=True) from None

    async def get_task(self, key, task_id):
        return dict_response(
            await self._once("GET", f"/task/{quote(task_id, safe='')}", key)
        )

    async def wait_task(self, key, task_id, interval, timeout):
        interval = max(1.5, interval)
        delay = interval
        try:
            async with asyncio.timeout(timeout):
                while True:
                    await asyncio.sleep(delay)
                    try:
                        task = await self.get_task(key, task_id)
                    except PixAIError as exc:
                        # 新任务可能暂时 404。网络类错误和 404 统一退避，受总超时约束。
                        if exc.status not in RETRYABLE and exc.status != 404:
                            raise
                        delay = min(60, delay * 2)
                        continue
                    if task.get("status") in TERMINAL:
                        return task
                    # 未知状态继续查询，不假定任务已经完成或能释放队列名额。
                    delay = interval
        except TimeoutError:
            raise TaskTimeout("等待 PixAI 生成超时，任务可能仍在运行。") from None

    async def get_version(self, key, version_id):
        return dict_response(
            await self.get(
                f"/generation-model-version/{quote(version_id, safe='')}", key
            )
        )

    async def search(self, key, kind, keyword, base_type="", offset=0):
        params = {"usageType": kind, "keyword": keyword, "size": 10, "offset": offset}
        if kind == "LORA" and base_type:
            params["loraBaseModelTypes"] = base_type
        return dict_response(
            await self.get("/generation-model/search", key, params=params)
        )

    async def validate_size(self, key, version, width, height):
        sizes = dict_response(
            await self.get(
                f"/generation-model/{quote(version, safe='')}/size-config", key
            )
        )
        ranges = sizes.get("ranges")
        if not isinstance(ranges, list) or not ranges:
            raise PixAIError("PixAI 未返回可校验的模型尺寸范围，请使用画幅档位。")
        for size in ranges:
            if (
                not isinstance(size, dict)
                or size.get("accessStatus") == "membership_required"
            ):
                continue
            presets = size.get("presets")
            if isinstance(presets, list) and any(
                isinstance(preset, dict)
                and preset.get("width") == width
                and preset.get("height") == height
                and preset.get("accessStatus") != "membership_required"
                for preset in presets
            ):
                return
            values = [
                size.get(key)
                for key in ("minWidth", "maxWidth", "minHeight", "maxHeight", "step")
            ]
            if not all(type(value) is int and value > 0 for value in values):
                continue
            min_w, max_w, min_h, max_h, step = values
            if (
                min_w <= width <= max_w
                and min_h <= height <= max_h
                and width % step == height % step == 0
            ):
                return
        raise PixAIError("精确尺寸不在该模型可用的 PixAI 范围或预设内。")

    async def video_url(self, key, media_id):
        data = await self.get("/media/batch", key, params={"ids": media_id})
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("id") == media_id:
                    return str(media_url(item.get("fileUrl")))
        raise PixAIError("PixAI 未返回对应视频的下载地址。")

    async def upload_image(self, key, path, content_type):
        target = dict_response(
            await self._once("POST", "/media/image/upload-url", key, payload={})
        )
        upload_url = media_url(target.get("uploadUrl"))
        external_id = target.get("externalId")
        if not isinstance(external_id, str) or not external_id:
            raise PixAIError("PixAI 上传响应缺少 externalId。")
        if upload_url.scheme != "https":
            raise PixAIError("PixAI 上传地址必须使用 HTTPS。")
        session, connection = self._connection(upload_url, allow_proxy=True)
        try:
            with path.open("rb") as source:
                async with session.put(
                    upload_url,
                    data=source,
                    headers={"Content-Type": content_type},
                    allow_redirects=False,
                    **connection,
                ) as result:
                    if not 200 <= result.status < 300:
                        raise PixAIError(f"首帧上传失败（HTTP {result.status}）。")
        except (aiohttp.ClientError, TimeoutError):
            raise PixAIError("上传首帧时网络中断或超时。") from None
        return response_id(
            await self._once(
                "POST",
                "/media/image/register",
                key,
                payload={"externalId": external_id},
            )
        )

    async def download(
        self, url, destination: Path, *, video=False, pixai_output=False
    ):
        limit = VIDEO_LIMIT if video else IMAGE_LIMIT
        for attempt in range(3):
            try:
                return await self._download(
                    url, destination, limit, video, pixai_output
                )
            except PixAIError as exc:
                if exc.status not in RETRYABLE or exc.status == 0 or attempt == 2:
                    raise
            except (aiohttp.ClientError, TimeoutError):
                if attempt == 2:
                    raise PixAIError("下载媒体时网络中断、地址不可达或超时。") from None
            await asyncio.sleep(1.5 * 2**attempt)

    async def _download(self, url, destination, limit, video, pixai_output):
        target = media_url(url)
        timeout = aiohttp.ClientTimeout(
            total=120 if video else 35, connect=8, sock_read=20
        )
        temporary = destination.with_suffix(".partial")
        try:
            # 逐跳验证跳转，防止 QQ 附件 URL 或 CDN 跳入内网；按真实文件头识别媒体。
            for step in range(5):
                session, connection = self._connection(target, allow_proxy=pixai_output)
                async with session.get(
                    target,
                    allow_redirects=False,
                    timeout=timeout,
                    **connection,
                ) as result:
                    if result.status in {301, 302, 303, 307, 308}:
                        try:
                            target = media_url(
                                str(
                                    target.join(
                                        URL(result.headers["Location"], encoded=True)
                                    )
                                )
                            )
                        except (KeyError, ValueError):
                            raise PixAIError("媒体地址跳转无效。") from None
                        continue
                    if result.status != 200:
                        raise PixAIError(
                            f"下载媒体失败（HTTP {result.status}）。",
                            status=result.status,
                        )
                    if (
                        result.content_length is not None
                        and result.content_length > limit
                    ):
                        raise PixAIError("媒体文件超过插件的大小上限。")
                    try:
                        head = await result.content.readexactly(12)
                    except asyncio.IncompleteReadError:
                        raise PixAIError("下载的媒体文件为空或已损坏。") from None
                    if video:
                        if head[4:8] != b"ftyp":
                            raise PixAIError("PixAI 视频下载结果不是 MP4。")
                        suffix, content_type = ".mp4", "video/mp4"
                    else:
                        suffix, content_type = image_format(head)
                    size = len(head)
                    async with aiofiles.open(temporary, "wb") as output:
                        await output.write(head)
                        async for chunk in result.content.iter_chunked(65536):
                            size += len(chunk)
                            if size > limit:
                                raise PixAIError("媒体文件超过插件的大小上限。")
                            await output.write(chunk)
                    file = destination.with_suffix(suffix)
                    temporary.replace(file)
                    return file, content_type
            raise PixAIError("媒体地址跳转次数过多。")
        finally:
            temporary.unlink(missing_ok=True)
