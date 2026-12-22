"""Light Switch — players can turn a generated scene's lights on and off.

The module reads a flag on each AmbientLight, so the flag is written where the
lights are built (OrchestratorDeployMixin._scene_setup_to_canvas), not on the scene.
"""

from campaign.modules.registry import ModuleIntegration, register


register(ModuleIntegration(module_id="light-switch"))
