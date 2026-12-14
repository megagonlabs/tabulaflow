# Build with TabulaFlow

At the core of TabulaFlow is a minimalist, async-native Python library for building
and researching data agents. It was the first thing we built when we started this project because existing libraries
lacked the abstractions we needed. Its building blocks allow you to write agent
logic that runs across different database backends and research benchmarks. The same library
powers the [TabulaFlow data agent](../index.md).

You can use any of these building blocks to create
data applications with (e.g. data agents) or without an LLM (e.g., interactive dashboards). Choose the
building blocks you need:

- [Data connectors](data-connectors.md): inspect schemas and query SQL
  databases, Neo4j, SPARQL endpoints, files, and datasets through a unified
  async interface.
- [Extraction and enrichment](extraction-and-enrichment.md): turn documents
  into structured records and enrich DataFrames with new fields.
- [Chat sessions](chat-sessions.md): use `ChatSession` to converse
  across multiple data sources, run tools, and stream answers and progress,
  with automatic context compaction for long conversations.
- [Structured outputs](structured-outputs.md): let agents produce tables, charts, maps,
  and graphs as structured artifacts by defining declarative specifications, with optional lazy data resolution for
  parameter-driven interaction.
- [Custom agents](custom-agents.md): combine reusable query, visualization, and
  document tools with your own functions and actions, without adopting `ChatSession`.
- [Schema and result formatting](api/output.md#formatting): turn structured
  schemas and query results into readable text for LLM prompts or human
  inspection.

These building blocks are fully typed and organized into four layers:
`core <- data <- output <- agents`. See the
[API reference](api-reference.md) for how they fit together.

## Example: Chat with two data sources

Sales orders and support tickets live in separate commerce and helpdesk systems.
Join them by customer ID to compare each customer's revenue with open
high-priority issues, with an inspectable chart and table.

An in-memory DuckDB workspace lets the agent join results from separate
connections without modifying either source.

```python title="quick_start.py"
--8<-- "tabulaflow/examples/quick_start.py:example"
```

??? example-details no-copy "Sample output"

    ```text
    --8<-- "examples/results/library-quick-start.txt"
    ```

`result.text` contains the answer; `result.output` contains the chart and table
specifications. See [Structured outputs](structured-outputs.md) for
parameter-driven outputs.

## Try it yourself

Install TabulaFlow once with [`uv`](https://docs.astral.sh/uv/), set your API
key, and run the bundled example:

```bash
uv tool install tabulaflow
export OPENAI_API_KEY="your-api-key"
tabulaflow examples run quick-start
```

To use another provider, see [Use models in code](../models.md#use-models-in-code).

The tool installation can run every bundled example from any directory. For an
example without an API key, try [Data connectors](data-connectors.md).

## Build in your project

Install TabulaFlow in a Python project when you are ready to import it in your
own code:

=== "uv"

    ```bash
    uv add tabulaflow
    ```

=== "pip"

    ```bash
    pip install tabulaflow
    ```

This installs everything: the Python library, every model provider and data
connector, and the `tabulaflow` data-agent application.

### Install only what you need

`tabulaflow-slim` is the same library without the application. Choose its
extras for the models, data sources, and features you use:

=== "uv"

    ```bash
    uv add "tabulaflow-slim[openai,postgres]"
    ```

=== "pip"

    ```bash
    pip install "tabulaflow-slim[openai,postgres]"
    ```

| Category | Extras |
| --- | --- |
| Models | `openai`, `anthropic`, `google`, `xai`, `groq`, `mistral`, `bedrock` |
| Data sources | `postgres`, `mysql`, `snowflake`, `bigquery`, `neo4j` |
| Features | `browser`, `research`, `langfuse`, `phoenix` |

Files, SQLite, DuckDB, SPARQL, and Hugging Face datasets need no extra.
Using a feature without its extra raises an error naming the extra to install.
