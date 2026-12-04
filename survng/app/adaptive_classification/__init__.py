"""Detector-agnostic adaptive object classification.

The package trains a lightweight head on cached embeddings. It does not load
the primary detector, write incident evidence, or require a camera worker.
"""

from .contracts import AOC_VERSION, ANIMAL_LABEL_MAP, ANIMAL_PIPELINE

__all__ = ["AOC_VERSION", "ANIMAL_LABEL_MAP", "ANIMAL_PIPELINE"]
