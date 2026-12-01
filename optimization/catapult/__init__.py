"""Small-search tools for fixed-topology catapult designs."""

from .model import Experiment, ParameterSpec, load_experiment
from .scoring import ScoreResult, score_telemetry
from .search import SearchResult, Trial, cma_es_search, random_search
from .framework import cma_es_template_search, template_from_experiment

__all__ = [
    "Experiment",
    "ParameterSpec",
    "ScoreResult",
    "SearchResult",
    "Trial",
    "cma_es_search",
    "cma_es_template_search",
    "load_experiment",
    "random_search",
    "score_telemetry",
    "template_from_experiment",
]
