"""Public template registry. No collector or API dependencies."""
from datetime import datetime
from zoneinfo import ZoneInfo
from renderer.config import RenderConfig
from renderer.drawing import Painter
from renderer.templates import dashboard_v1

TEMPLATES = {"dashboard_v1": dashboard_v1.render}


def render_dashboard(data, *, template="dashboard_v1", config=None, now=None, device_state=None, subscription_state=None):
    config = config or RenderConfig()
    if config.width < config.design_width or config.height < config.design_height:
        raise ValueError(f"dashboard_v1 requires at least {config.design_width}x{config.design_height} pixels for readable text")
    if template not in TEMPLATES:
        raise ValueError(f"Unknown template: {template}")
    tz = ZoneInfo(config.timezone)
    now = now or datetime.now(tz)
    if now.tzinfo is None:
        raise ValueError("now must include timezone")
    painter = Painter(config)
    image = TEMPLATES[template](painter, data, now.astimezone(tz), device_state=device_state,
                              subscription_state=subscription_state)
    colors = image.getcolors(maxcolors=4)
    if colors is None or not {color for _, color in colors}.issubset({config.black, config.white, config.red}):
        raise ValueError("Renderer produced pixels outside the three-color palette")
    return image, painter.text_bounds
