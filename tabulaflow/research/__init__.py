"""Benchmark datasets, research agents, evaluation metrics, and pipelines."""

from tabulaflow._extras import require_extra

require_extra("research", "datasets", "gdown", "huggingface_hub", "opentelemetry.sdk", "sqlglot", "tiktoken", "tqdm")
