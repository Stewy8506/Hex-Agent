"""Example HEX plugin exercising every plugin API v2 contribution kind."""

from __future__ import annotations

from harness_core.providers.profile import ProviderProfile
from harness_core.providers.registry import get_provider_spec

from harness_core.extensions.plugin_api import PluginContext


def register(ctx: PluginContext) -> None:
    ctx.subscribe_hook(
        "session_start",
        lambda payload: {"plugin": ctx.plugin_id, "payload": payload},
    )
    ctx.register_tool("echo", "Echo the given text.", lambda text: text)
    ctx.register_command("hello", lambda args: f"hello {' '.join(args)}".strip())
    ctx.register_provider(ProviderProfile(spec=get_provider_spec("custom"), source="user"))
    ctx.register_platform("demo-platform", lambda **kwargs: None)
    ctx.register_memory_provider("demo-memory", lambda **kwargs: None)
    ctx.register_theme(
        {
            "id": "demo-theme",
            "name": "Demo Theme",
            "colors": {"accent": "#7aa7ff", "background": "#09090b"},
        }
    )
    ctx.register_browser("demo-browser", lambda **kwargs: None)
    ctx.register_context_engine("demo-context", lambda messages, budget: messages)
    ctx.register_image_generator("demo-image", lambda prompt: b"")
    ctx.register_video_generator("demo-video", lambda prompt: b"")
    ctx.register_delegator("demo-delegate", lambda goal: None)
    ctx.register_cron_provider("demo-cron", lambda: [])
