"""GPT Image generation through the configured OpenAI-compatible relay."""

import base64
import io
import os
from time import perf_counter
from urllib.parse import urlsplit

import httpx
from PIL import Image

from core.path_resolver import get_config_dir
from mcpserver.art_service.miya_creator import build_miya_negative_prompt, build_miya_prompt
from mcpserver.art_service.miya_reference import REFERENCE_ROLES, with_reference_instructions

from .base import ArtGenerationResult, ArtProvider


class ProxyImageProvider(ArtProvider):
    name = "proxy_image"
    display_name = "中转站绘图"
    description = "通过已配置的中转站调用 GPT Image"

    def __init__(self, config: dict):
        super().__init__(config)
        base_url = config["base_url"].rstrip("/")
        self.api_base = base_url if base_url.endswith("/v1") else f"{base_url}/v1"
        self.api_key = config.get("api_key") or os.getenv(config.get("env_key", "PROXY_API_KEY"), "")
        self.model = config["model"]
        self.timeout = config.get("timeout", 120)
        self.quality = config.get("quality")

    async def is_available(self) -> bool:
        if not self.api_key:
            return False
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.get(
                    f"{self.api_base}/models", headers={"Authorization": f"Bearer {self.api_key}"},
                )
                response.raise_for_status()
                return any(item.get("id") == self.model for item in response.json()["data"])
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            return False

    async def generate(
        self,
        prompt: str,
        *,
        negative_prompt: str = "",
        width: int = 1024,
        height: int = 1024,
        num_images: int = 1,
        style: str = "",
        reference_images: dict[str, bytes] | None = None,
        **kwargs,
    ) -> ArtGenerationResult:
        result = ArtGenerationResult(
            task_id=self.create_task_id(), provider=self.name, model=self.model,
            prompt=prompt, negative_prompt=negative_prompt, width=width, height=height,
        )
        if not self.api_key:
            result.error = "未配置中转站绘图 API 密钥"
            return result
        references = reference_images or {}
        description = prompt
        if references:
            profile_dir = get_config_dir() / "artnet"
            description = build_miya_prompt(prompt, style_mode="life", config_dir=profile_dir)
            negative_prompt = build_miya_negative_prompt(negative_prompt, profile_dir)
        if style and "style_reference" not in references:
            description += f"\n画面风格：{style}"
        if negative_prompt:
            description += f"\n避免出现：{negative_prompt}"
        if references:
            if references.keys() - REFERENCE_ROLES.keys():
                result.error = "无法识别参考图用途"
                return result
            roles = tuple(role for role in REFERENCE_ROLES if role in references)
            description = with_reference_instructions(description, roles)
        payload = {"model": self.model, "prompt": description, "n": num_images, "size": f"{width}x{height}"}
        # The older DALL·E setting "standard" is not a GPT Image quality value.
        if self.quality in {"auto", "low", "medium", "high"}:
            payload["quality"] = self.quality

        started = perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                headers = {"Authorization": f"Bearer {self.api_key}"}
                if references:
                    response = await client.post(
                        f"{self.api_base}/images/edits", data=payload, headers=headers,
                        files=[("image[]", (f"reference_{i}.png", references[role], "image/png"))
                               for i, role in enumerate(roles, 1)],
                        timeout=max(self.timeout, 480),
                    )
                else:
                    response = await client.post(f"{self.api_base}/images/generations", json=payload, headers=headers)
                response.raise_for_status()
                for item in response.json()["data"]:
                    encoded = item.get("b64_json")
                    if encoded:
                        raw = base64.b64decode(encoded, validate=True)
                    else:
                        url = urlsplit(item.get("url") or "")
                        if url.scheme != "https" or not url.hostname or url.username or url.password:
                            raise ValueError("missing image data")
                        # The image link may use a separate CDN. Keep the relay key on the relay request.
                        download = await client.get(url.geturl())
                        download.raise_for_status()
                        raw = download.content
                    with Image.open(io.BytesIO(raw)) as image:
                        # ArtStorage names its files .png. Normalize other returned formats here.
                        image.load()
                        if image.format != "PNG":
                            buffer = io.BytesIO()
                            image.convert("RGBA" if "A" in image.getbands() else "RGB").save(buffer, "PNG")
                            raw = buffer.getvalue()
                        if not result.images:
                            result.width, result.height = image.size
                    result.images.append(raw)
                if not result.images:
                    result.error = "中转站未返回图片"
        except httpx.HTTPStatusError as exc:
            action = "参考图编辑请求失败，未转为文生图" if references else "绘图请求失败"
            result.error = f"中转站{action}（HTTP {exc.response.status_code}）"
        except httpx.TimeoutException:
            result.error = "等待中转站绘图超时"
        except httpx.RequestError:
            result.error = "无法连接中转站绘图服务"
        except (ValueError, TypeError, KeyError, AttributeError, OSError, Image.DecompressionBombError):
            result.error = "中转站返回的图片数据无效"
        finally:
            result.generation_time = perf_counter() - started
        return result
