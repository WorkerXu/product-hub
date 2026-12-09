"""Pluggable BrowserProvider abstraction for GeeFox Actuator.

Modified 2026-12-09 for Product Hub: added `NoBrowserProvider` for browser-optional
(`browserMode: "none"`) API/script/DB/file dataflow execution without Chrome/Playwright binaries.

Defaults to official Async Playwright with automatic system Edge/Chrome fallback
when bundled Chromium is not yet downloaded, plus built-in CDP attach support
and an extensible registry for custom providers (e.g. patchright / cloakbrowser).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable
from playwright.async_api import Browser, BrowserContext, Playwright, async_playwright


class BrowserProvider(ABC):
    """Abstract interface for launching or attaching to a Playwright-compatible Browser."""

    kind: str = "playwright"
    active_fingerprint: dict[str, Any] | None = None
    preserves_user_viewport: bool = False
    page_scoped_routing_only: bool = False
    supports_proxy_override: bool = True
    supports_cloak_fingerprint: bool = True

    def can_reuse_for(self, other: BrowserProvider) -> bool:
        return type(self) is type(other)

    @abstractmethod
    async def start(self) -> Browser:
        """Start or connect to a browser instance."""

    @abstractmethod
    async def new_context(self, **context_kwargs: Any) -> BrowserContext:
        """Create an isolated BrowserContext."""

    async def recreate_context(self, existing: BrowserContext | None = None, **context_kwargs: Any) -> BrowserContext:
        """Replace an active BrowserContext with a fresh one (e.g. after switching proxy)."""
        if existing is not None and self.owns_context(existing):
            try:
                await existing.close()
            except Exception:
                pass
        return await self.new_context(**context_kwargs)

    async def recreate_browser(self, existing: BrowserContext | None = None, **context_kwargs: Any) -> BrowserContext:
        """Replace the underlying browser process and return a fresh context when launch args change."""
        return await self.recreate_context(existing, **context_kwargs)

    def spawn_isolated(self, **kwargs: Any) -> BrowserProvider:
        """Create an isolated child provider sharing the same binary configuration."""
        raise NotImplementedError(f"BrowserProvider '{type(self).__name__}' does not support isolated spawning.")

    def owns_context(self, context: BrowserContext) -> bool:
        return True

    @abstractmethod
    async def close(self) -> None:
        """Release browser and underlying Playwright resources."""


class StandardPlaywrightProvider(BrowserProvider):
    """Default official Async Playwright provider."""

    def __init__(
        self,
        browser_type: str = "chromium",
        headless: bool = True,
        channel: str | None = None,
        proxy_url: str | None = None,
        launch_args: list[str] | None = None,
    ) -> None:
        self.browser_type = browser_type
        self.headless = headless
        self.channel = channel
        self.proxy_url = proxy_url
        self.launch_args = launch_args or [
            "--disable-blink-features=AutomationControlled",
            "--no-default-browser-check",
        ]
        self._pw: Playwright | None = None
        self._browser: Browser | None = None

    async def start(self) -> Browser:
        if self._browser and self._browser.is_connected():
            return self._browser

        self._pw = await async_playwright().start()
        launcher = getattr(self._pw, self.browser_type, self._pw.chromium)

        kwargs: dict[str, Any] = {
            "headless": self.headless,
            "args": self.launch_args,
        }
        if self.proxy_url:
            kwargs["proxy"] = {"server": self.proxy_url}
        if self.channel:
            kwargs["channel"] = self.channel

        try:
            self._browser = await launcher.launch(**kwargs)
            return self._browser
        except Exception as first_err:
            # If bundled Chromium isn't installed locally yet, fall back to system Chrome / Edge
            if self.browser_type == "chromium" and not self.channel:
                for fallback_channel in ("chrome", "msedge"):
                    try:
                        fb_kwargs = {**kwargs, "channel": fallback_channel}
                        self._browser = await launcher.launch(**fb_kwargs)
                        return self._browser
                    except Exception:
                        continue
            await self.close()
            raise first_err

    async def new_context(self, **context_kwargs: Any) -> BrowserContext:
        for cloak_only_key in (
            "fingerprint_config",
            "proxy_spec",
            "force_geoip_refresh",
            "custom_profile_dir",
            "profile_name",
        ):
            context_kwargs.pop(cloak_only_key, None)
        browser = await self.start()
        if "proxy" in context_kwargs:
            if context_kwargs["proxy"] is None:
                context_kwargs.pop("proxy", None)
        elif self.proxy_url:
            context_kwargs["proxy"] = {"server": self.proxy_url}
        context_kwargs.setdefault("ignore_https_errors", True)
        return await browser.new_context(**context_kwargs)

    async def close(self) -> None:
        if self._browser:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None


class CDPBrowserProvider(BrowserProvider):
    """Connects over Chrome DevTools Protocol to an external or stealth browser."""

    def __init__(self, cdp_endpoint: str) -> None:
        self.cdp_endpoint = cdp_endpoint
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._borrowed_context: BrowserContext | None = None

    async def start(self) -> Browser:
        if self._browser and self._browser.is_connected():
            return self._browser
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.connect_over_cdp(self.cdp_endpoint)
        return self._browser

    async def new_context(self, **context_kwargs: Any) -> BrowserContext:
        if context_kwargs.get("proxy") is None:
            context_kwargs.pop("proxy", None)
        browser = await self.start()
        if browser.contexts and self._borrowed_context is None and "proxy" not in context_kwargs:
            self._borrowed_context = browser.contexts[0]
            return self._borrowed_context
        return await browser.new_context(**context_kwargs)

    def owns_context(self, context: BrowserContext) -> bool:
        return context is not self._borrowed_context

    async def close(self) -> None:
        # Disconnect cleanly without killing external user-managed browser process
        self._browser = None
        self._borrowed_context = None
        if self._pw:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None


class NoBrowserProvider(BrowserProvider):
    """Lightweight provider for non-browser workflows (`browserMode: 'none'` or no browser nodes)."""

    kind: str = "none"
    supports_cloak_fingerprint: bool = False

    def validate(self) -> None:
        return None

    async def start(self) -> Browser:
        raise RuntimeError("当前流程运行在无浏览器模式，未启动浏览器实例。")

    async def new_context(self, **context_kwargs: Any) -> BrowserContext:
        raise RuntimeError("当前流程运行在无浏览器模式，无法创建浏览器上下文。")

    async def close(self) -> None:
        return None


_PROVIDER_REGISTRY: dict[str, Callable[..., BrowserProvider]] = {
    "playwright": StandardPlaywrightProvider,
    "cdp": CDPBrowserProvider,
    "none": NoBrowserProvider,
}


def register_browser_provider(name: str, factory: Callable[..., BrowserProvider]) -> None:
    """Register a custom BrowserProvider (e.g. patchright or cloakbrowser)."""
    _PROVIDER_REGISTRY[name] = factory


def create_browser_provider(provider_name: str = "playwright", **kwargs: Any) -> BrowserProvider:
    if provider_name not in _PROVIDER_REGISTRY:
        raise ValueError(
            f"Unknown browser provider '{provider_name}'. Registered: {list(_PROVIDER_REGISTRY)}"
        )
    return _PROVIDER_REGISTRY[provider_name](**kwargs)
