# Structured outputs

Work with an agent's results as data, not just text. Tables, charts, maps, and
graphs have structured specifications that your application can inspect,
serialize, and render. Their data can resolve on demand as parameter selections
change. Use outputs from a chat session or construct them without an agent.

## Use outputs from a session

After `result = await session.run(...)`, resolve the returned artifacts and
inspect their data and queries:

```python
from tabulaflow.output.resolver import (
    OutputResolver,
    ResolvedChartArtifact,
    ResolvedTableArtifact,
    UnavailableArtifact,
)

resolved = await OutputResolver(session.output_store).resolve(result.output)
for artifact in resolved.artifacts:
    if isinstance(artifact, UnavailableArtifact):
        print("Unavailable:", artifact.artifact_id, artifact.reason)
    elif isinstance(artifact, (ResolvedTableArtifact, ResolvedChartArtifact)):
        print("Artifact:", artifact.label)
        print("Source:", artifact.result.metadata.connector_alias)
        print("SQL:", artifact.result.metadata.query)
        print("DataFrame:\n", artifact.result.df)
```

Chart artifacts also expose their Vega-Lite specification as `artifact.spec`.
Your frontend can render the resolved artifacts directly.

## Example: Warehouse transfer graph

You're reviewing transfers between warehouses. Explore the transfers as an
interactive graph without using a graph database, with a filter for the minimum
transfer size.

??? example-details "Create the sample database"

    ```python
    --8<-- "tabulaflow/examples/structured_outputs.py:data-imports"

    --8<-- "tabulaflow/examples/structured_outputs.py:connect"
    --8<-- "tabulaflow/examples/structured_outputs.py:registry"
    --8<-- "tabulaflow/examples/structured_outputs.py:sample-data"
    ```

```python
--8<-- "tabulaflow/examples/structured_outputs.py:store-imports"

--8<-- "tabulaflow/examples/structured_outputs.py:store"
```

## Add interactive controls

Declare a minimum transfer size and a query that uses it. Creating the source
does not execute the query:

```python
--8<-- "tabulaflow/examples/structured_outputs.py:parameter-imports"

--8<-- "tabulaflow/examples/structured_outputs.py:source"
```

`NumberParameter` provides the bounds and default for a slider or numeric input.
Use `ChoiceParameter` for a fixed set of options. See
[parameters and selections](api/output.md#parameters-and-selections).

## Resolve data on demand

Share the source between a table and a graph. Origin and destination values
become graph nodes; each transfer becomes a directed edge:

```python
--8<-- "tabulaflow/examples/structured_outputs.py:artifact-imports"

--8<-- "tabulaflow/examples/structured_outputs.py:artifacts"
```

Change the selection without another model call. Both artifacts share one
query result, and returning to an earlier selection reuses that result:

```python
--8<-- "tabulaflow/examples/structured_outputs.py:resolve-imports"

--8<-- "tabulaflow/examples/structured_outputs.py:resolve"
```

??? example-details no-copy "Sample output"

    ```text
    --8<-- "examples/results/library-transfers.txt"
    ```

After [installing TabulaFlow](quick-start.md#try-it-yourself), run the complete
example without a database server or API key:

```bash
tabulaflow examples run structured-outputs
```

See [result storage](api/output.md#result-storage) for persistence and cache behavior.

## Reopen stored results

Pass a persistent store to `ChatSession` to keep results and visualizations
after Python exits. Each turn with cards saves its output automatically,
including card order, labels and defaults. Text-only turns don't add an output.

```python
from tabulaflow.agents import ChatSession
from tabulaflow.output.store import OutputStore

with OutputStore.create("analysis") as store:
    async with ChatSession(registry, model=model, reasoning="medium", output_store=store) as session:
        result = await session.run("Show sales by month as a bar chart.")
        print(result.output_id)
```

In a later process, discover and resolve the saved cards without a model or a database connection:

```python
from tabulaflow.output.resolver import OutputResolver
from tabulaflow.output.store import OutputStore

with OutputStore.open("analysis") as store:
    resolver = OutputResolver(store)
    for output_id, output in store.list_outputs().items():
        resolved = await resolver.resolve(output)
        print(output_id, [card.label for card in resolved.artifacts])
```

Use `store.get_output(output_id)` for a specific output, or `store.add_output(output)`
to save a specification you built yourself. `list_artifacts()`, `list_sources()`
and `list_results()` also include exploratory work that wasn't presented.
The store doesn't contain conversation text.

Keep the whole directory together. It contains query text and result data,
including previously explored parameter selections. Pass `registry=registry`
to `OutputResolver` only if you want to run queries for new selections.
