"""FXMaster — Weather and visual mood overlays.

Registration only: weather is played at runtime by immersion/weather_fx.py when
the GM narrates it, not written at deploy.
"""

from campaign.modules.registry import ModuleIntegration, register


register(ModuleIntegration(module_id="fxmaster"))
