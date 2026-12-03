"""Benchmark-agnostic Harbor harness adapters: ``-a harness_adapters.<module>:<Class>``.

Each adapter subclasses an existing agent (``PenguinAgent`` or a Harbor 0.23.0 installed
agent) and adds the shared options, outputs and secret handling from ``common``. Put the
``agents/`` directory of this repository on ``PYTHONPATH`` before running Harbor.
"""
