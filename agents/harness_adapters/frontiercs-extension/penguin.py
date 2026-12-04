"""Thin measurement hooks around the unchanged native Penguin solver."""
from harness_adapters.penguin import FrontierPenguin as StandardAgent
from harness_adapters.penguin import FrontierPenguinOptions as StandardOptions
from .util.runtime import MeasurementFeatures, MeasurementOptions


class FrontierPenguinOptions(MeasurementOptions, StandardOptions):
    pass


class FrontierPenguin(MeasurementFeatures, StandardAgent):
    options_model = FrontierPenguinOptions

    async def _run_harness(self, instruction, environment, context):
        return await StandardAgent.run(self, instruction, environment, context)
