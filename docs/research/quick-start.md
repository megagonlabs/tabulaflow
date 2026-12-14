# TabulaFlow for Researchers

TabulaFlow Research extends the main Python library for AI and database researchers working
on text-to-SQL and data agents. Its main building blocks include benchmark
loaders, agents, evaluation metrics, and experiment pipelines. It is
designed around principles that enable flexible, rapid, and transparent
experiments:

- **Benchmark-ready.** Run BIRD-SQL, Spider 2.0, Beaver, ARCS, AMBROSIA-S, and
  CypherBench with managed setup and official leaderboard metrics.
- **Reusable agent logic.** One agent implementation runs on all benchmarks.
- **Transparent and fully typed.** Work with typed tasks, schemas, and
  predictions rather than black-box dictionaries or schema strings. Write
  Python instead of YAML.
- **Async-native for large-scale concurrency.** Task inference, LLM calls, and
  database queries are async and parallelizable, with configurable concurrency
  controls that can make full use of provider limits.
- **Modular and extensible.** Use any building blocks you need, or extend them by
  implementing their public protocols.
- **Built-in tracking.** Record trajectories, token usage, and latency for
  analysis, with optional Langfuse and Phoenix tracing.
- **Simple and performant agents.** Simple yet state-of-the-art agent
  implementations provide a performant starting point.

## Example: Evaluate a full-schema agent

Run a full-schema agent on three BIRD-SQL tasks concurrently, execute its
queries, and measure execution accuracy:

```python title="research_quick_start.py"
--8<-- "tabulaflow/examples/research_quick_start.py:example"
```

??? example-details no-copy "Sample output"

    ```text
    --8<-- "examples/results/research-quick-start.txt"
    ```

See [saving a run](running-experiments.md#save-and-restore-a-run) to persist
results from the Python API.

## Try it yourself

Install TabulaFlow with [`uv`](https://docs.astral.sh/uv/), download BIRD-SQL,
and set an OpenAI API key:

```bash
uv tool install tabulaflow
tabulaflow benchmark download bird-sql
export OPENAI_API_KEY="your-api-key"
```

To use another provider, see [Use models in code](../models.md#use-models-in-code) and pass
its `provider:model` identifier through `--llm` or `BasicAgentConfig`.

### Run with the CLI

Run a standard end-to-end experiment:

```bash
tabulaflow benchmark run bird-sql --split dev --sample-size 3
```

### Run the Python example

Run the Python API example shown above:

```bash
tabulaflow examples run research-quick-start
```

## Build in your project

Install TabulaFlow in a Python project when you are ready to write your own
research code:

=== "uv"

    ```bash
    uv add tabulaflow
    ```

=== "pip"

    ```bash
    pip install tabulaflow
    ```

This is the recommended setup for research: it includes every benchmark's
dependencies and the `tabulaflow benchmark` commands.

### Install only what you need

`tabulaflow-slim[research]` installs the research toolkit with OpenAI models,
without the application. Some benchmarks also need a database extra:

=== "uv"

    ```bash
    uv add "tabulaflow-slim[research,mysql]"
    ```

=== "pip"

    ```bash
    pip install "tabulaflow-slim[research,mysql]"
    ```

| Benchmark | Extras |
| --- | --- |
| BIRD-SQL, Spider 2.0 dbt, AMBROSIA, ARCS | `research` |
| Beaver | `research,mysql` |
| CypherBench | `research,neo4j` |
| Spider 2.0 Snow | `research,snowflake` |
| Spider 2.0 Lite | `research,bigquery,snowflake` |

For the `tabulaflow benchmark` commands, install the CLI separately with
`uv tool install tabulaflow`. For other models and features, see
[all extras](../library/quick-start.md#install-only-what-you-need).

## Explore the toolkit

- [Benchmarks](benchmarks.md): choose, install, and load benchmark tasks.
- [Agents](agents.md): choose and configure a built-in method.
- [Running experiments](running-experiments.md): scale, save, and compare runs.
- [Evaluation and analysis](evaluation.md): choose metrics and inspect results.
- [Extend the toolkit](extending.md): use your own agents, datasets, and metrics.
- [API reference](api-reference.md): look up contracts, fields, and signatures.
