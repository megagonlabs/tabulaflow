# Data connectors

Use connectors to inspect schemas and query SQL databases, Neo4j, and SPARQL
endpoints directly, without an agent or model call.

If you've used LiteLLM or Pydantic AI to work with different model providers,
TabulaFlow brings a similar approach to databases: a unified
async interface with structured schemas and query results. Queries stay in SQL,
Cypher, or SPARQL, so LLMs can draw on their existing training rather than learn
a new query language.

For SQL databases, the same awaited API works with both sync and async drivers.
Schema inspection gives you tables, columns, relationships, and sample values
in a consistent structure across SQL backends.

## Example: Find products to restock

You're preparing a stock order. Find products below their reorder points and
calculate how many units to buy.

```python
--8<-- "tabulaflow/examples/working_with_data.py:data-imports"

--8<-- "tabulaflow/examples/working_with_data.py:connect"
--8<-- "tabulaflow/examples/working_with_data.py:sample-data"
```

Query it and read the result as a DataFrame:

```python
--8<-- "tabulaflow/examples/working_with_data.py:query"
```

??? example-details no-copy "Sample output"

    ```text
    --8<-- "examples/results/library-inventory.txt"
    ```

Schema discovery includes columns, relationships, and sample values. Format
that schema for an LLM prompt or inspection:

```python
--8<-- "tabulaflow/examples/working_with_data.py:format-imports"

--8<-- "tabulaflow/examples/working_with_data.py:schema"
```

??? example-details no-copy "Sample output"

    ````text
    --8<-- "examples/results/library-inventory-schema.txt"
    ````

Save and restore the result, including its DataFrame and execution metadata:

```python
--8<-- "tabulaflow/examples/working_with_data.py:result-imports"

--8<-- "tabulaflow/examples/working_with_data.py:serialize"
```

After [installing TabulaFlow](quick-start.md#try-it-yourself), run the complete
example without a database server or API key:

```bash
tabulaflow examples run working-with-data
```

Connectors are async context managers, so `async with stock:` guarantees cleanup
even if an operation fails. You can also close one directly with
`await stock.close_async()`.

## Connect your own data

Open a CSV, Parquet file, dataset URL, or database URL directly:

```python
from tabulaflow.data import connect_data_source_async

inventory = await connect_data_source_async("inventory.csv", display_name="Inventory")
print(inventory.schema)
```

Files and Hugging Face datasets become queryable DuckDB tables. Use
`SQLConnector`, `Neo4jConnector`, or `SPARQLConnector` directly for backend-specific
options. See [opening sources](api/data.md#opening-sources).

With [`tabulaflow-slim`](quick-start.md#install-only-what-you-need), install the
extra for your database: `postgres`, `mysql` (also MariaDB), `snowflake`,
`bigquery`, or `neo4j`.

## Work with multiple sources

Use a [`DataConnectorRegistry`](api/data.md#connector-registry) to inspect a CSV,
a SQLite database, and Wikidata by alias. The registry closes all three connections
when the block ends.

```python
from tabulaflow.data import DataConnectorRegistry

async with DataConnectorRegistry() as registry:
    await registry.connect_async("inventory.csv", alias="inventory")
    await registry.connect_async("orders.sqlite", alias="orders")
    await registry.connect_async("wikidata", alias="knowledge")

    for alias in registry.list_aliases():
        connector = await registry.resolve_async(alias)
        print(alias, connector.schema)
```

`connect_async()` opens a read-only source and returns its connector. If you
already have a connector, use `registry.register(connector, alias="inventory")` instead.

You can also pass the registry to a [chat session](chat-sessions.md) to give an
agent access to the same sources.

## Control query execution

Set execution limits when opening a database:

```python
from tabulaflow.data import SQLConnector, SQLConnectorConfig

config = SQLConnectorConfig(
    query_timeout_seconds=30,
    max_query_concurrency=4,
    max_result_rows=10_000,
)
database = await SQLConnector.from_url_async(
    "sqlite:///inventory.sqlite", config=config
)
```

Connections default to read-only mode; the example enables writes to load data.
Schema and query caching are off by default. See [connector configuration](api/data.md#configuration)
for cache policies and backend-specific behavior.
