# Models and providers

TabulaFlow works with hundreds of models across more than 25 cloud and local
providers. It uses a main model for the conversation and a subagent model for
parallel work. Connect a provider once, and TabulaFlow remembers it.

## Connect a model

The first time you run `tabulaflow`, it asks you to connect a model. Choose a
provider, then paste an API key, sign in, or enter a server URL.

!!! tip "Use your ChatGPT, Claude, or Kimi plan"
    - **ChatGPT:** Choose **OpenAI → Sign in with ChatGPT**. Free plans work too.
    - **Claude:** Choose **Anthropic**, then **Claude subscription** if you're already signed in to Claude Code, or **Sign in with Claude**. Your plan must include Claude Code.
    - **Kimi:** Choose **Kimi (Moonshot AI) → Kimi subscription** for your region and paste your Kimi Code membership key.

    Requests from subagents also count toward your plan's usage limits.

Without a model, you can still connect data and browse it in the
[Data Explorer](app/connecting-data.md): choose **No model**. Run `/config`
later to connect one.

### Connect through a proxy

If your network requires a proxy, set `HTTP_PROXY` and `HTTPS_PROXY` before
launching TabulaFlow. On macOS, model requests can use the system proxy even
when these variables are unset.

To connect directly to local model servers, set `NO_PROXY` alongside the proxy
variables:

```bash
HTTP_PROXY=http://proxy.example.com:3128 \
HTTPS_PROXY=http://proxy.example.com:3128 \
NO_PROXY=localhost,127.0.0.1,::1 \
tabulaflow
```

On macOS, setting `NO_PROXY` alone can stop TabulaFlow from using the system
proxy. To bypass proxies for one launch, use `NO_PROXY='*' tabulaflow` if your
model provider honors `NO_PROXY`.

## Choose models

Run `/config` to change the models and how they run:

| Setting | Purpose |
| --- | --- |
| Model provider | Where models come from, such as a ChatGPT account, an API key, or a vLLM server, or **No model** to only explore data. For a ChatGPT account, also shows how much of the plan's usage limit is used |
| Model | Leads the conversation and plans tool use |
| Subagent model | Runs parallel extraction, classification, and other row-wise work. **Auto** uses a lighter partner of the main model when there is one, or the main model itself |
| Effort, Subagent effort | Reasoning effort, from `minimal` to `xhigh` |
| Parallel subagents | Limits workers per parallel task. **Auto** uses 2 with Claude Code or scales with the request limit (50 at 300/min). Changing connections resets it to **Auto**. |
| Request limit | Caps model requests per minute. Hidden and disabled when both models use Claude Code. |

Models are listed from the current provider. To use a model that is not listed,
type its name.

Choose models that support tool calling, have a large context window, and
produce reliable structured output. For vLLM,
[enable tool calling](https://docs.vllm.ai/en/stable/features/tool_calling/) on
the server.

## Use models in code

The Python library and research toolkit read credentials from environment
variables and take models as `provider:model` identifiers:

```bash
export ANTHROPIC_API_KEY="your-api-key"
```

=== "Python library"

    ```python
    async with ChatSession(
        registry=registry,
        model="anthropic:claude-sonnet-5",
        reasoning="medium",
    ) as session:
        ...
    ```

=== "Research CLI"

    ```bash
    tabulaflow benchmark run bird-sql --split dev --llm anthropic:claude-sonnet-5
    ```

With [`tabulaflow-slim`](library/quick-start.md#install-only-what-you-need), install
the provider's extra: `openai`, `anthropic`, `claude-agent`, `google`, `xai`, `groq`, `mistral`,
or `bedrock`. The `openai` extra also covers OpenAI-compatible providers such
as DeepSeek and OpenRouter. Use `google` for Gemini on Google Cloud, and both
`openai` and `bedrock` for Bedrock Mantle.

## Supported providers

| Provider | Connect in the app | Python and research CLI | Model prefix |
| --- | --- | --- | --- |
| [Alibaba Cloud Model Studio](https://pydantic.dev/docs/ai/models/openai/#alibaba-cloud-model-studio-dashscope) | API key | `ALIBABA_API_KEY` or `DASHSCOPE_API_KEY` | `alibaba:` |
| [Amazon Bedrock](https://pydantic.dev/docs/ai/models/bedrock/) | Environment variables only | AWS credential chain and `AWS_DEFAULT_REGION`, or `AWS_BEARER_TOKEN_BEDROCK` | `bedrock:` |
| [Anthropic](https://pydantic.dev/docs/ai/models/anthropic/) | Claude subscription or API key | `ANTHROPIC_API_KEY`, or [`claude auth login`](https://pydantic.dev/docs/ai/models/claude-agent/) for a subscription | `anthropic:`, or `claude-agent:` for a subscription |
| [Azure OpenAI](https://pydantic.dev/docs/ai/models/openai/#azure-ai-foundry) | Environment variables only | `AZURE_OPENAI_API_KEY` and `AZURE_OPENAI_ENDPOINT`; `OPENAI_API_VERSION` for versioned endpoints | `azure:` |
| [Cerebras](https://pydantic.dev/docs/ai/models/cerebras/) | API key | `CEREBRAS_API_KEY` | `cerebras:` |
| [Crusoe](https://pydantic.dev/docs/ai/models/crusoe/) | API key | `CRUSOE_API_KEY` | `crusoe:` |
| [DeepSeek](https://pydantic.dev/docs/ai/models/openai/#deepseek) | API key | `DEEPSEEK_API_KEY` | `deepseek:` |
| [Fireworks AI](https://pydantic.dev/docs/ai/models/openai/#fireworks-ai) | API key | `FIREWORKS_API_KEY` | `fireworks:` |
| [GitHub Copilot](https://pydantic.dev/docs/ai/models/github-copilot/) | Environment variables only | `GITHUB_COPILOT_API_KEY`, `GITHUB_COPILOT_API_TOKEN`, or `COPILOT_GITHUB_TOKEN` | `github-copilot:` |
| [Google Cloud](https://pydantic.dev/docs/ai/models/google/) | Environment variables only | Application Default Credentials with `GOOGLE_CLOUD_PROJECT` and optional `GOOGLE_CLOUD_LOCATION`, or `GOOGLE_API_KEY` for Vertex AI Express Mode | `google-cloud:` |
| [Google Gemini](https://pydantic.dev/docs/ai/models/google/) | API key | `GOOGLE_API_KEY` or `GEMINI_API_KEY` | `google:` |
| [Groq](https://pydantic.dev/docs/ai/models/groq/) | API key | `GROQ_API_KEY` | `groq:` |
| [Kimi (Moonshot AI)](https://www.kimi.com/code/docs/en/kimi-code/membership.html) | Subscription or API key | `MOONSHOTAI_API_KEY`; optional `MOONSHOTAI_BASE_URL` | `moonshotai:` |
| [Mistral](https://pydantic.dev/docs/ai/models/mistral/) | API key | `MISTRAL_API_KEY` | `mistral:` |
| [Nebius AI Studio](https://pydantic.dev/docs/ai/models/openai/#nebius-ai-studio) | API key | `NEBIUS_API_KEY` | `nebius:` |
| [Ollama](https://pydantic.dev/docs/ai/models/ollama/) | Environment variables only | `OLLAMA_BASE_URL`; optional `OLLAMA_API_KEY` | `ollama:` |
| [OpenAI](https://pydantic.dev/docs/ai/models/openai/) | ChatGPT sign-in or API key | `OPENAI_API_KEY`, or [`codex login`](https://pydantic.dev/docs/ai/models/openai-codex/) for a ChatGPT account | `openai:`, or `openai-codex:` for a ChatGPT account |
| [OpenRouter](https://pydantic.dev/docs/ai/models/openrouter/) | API key | `OPENROUTER_API_KEY` | `openrouter:` |
| [OVHcloud AI Endpoints](https://pydantic.dev/docs/ai/models/openai/#ovhcloud-ai-endpoints) | API key | `OVHCLOUD_API_KEY` | `ovhcloud:` |
| [Snowflake Cortex](https://pydantic.dev/docs/ai/models/snowflake/) | Environment variables only | `SNOWFLAKE_ACCOUNT` and `SNOWFLAKE_TOKEN` | `snowflake:` |
| [Together AI](https://pydantic.dev/docs/ai/models/openai/#together-ai) | API key | `TOGETHER_API_KEY` | `together:` |
| [Vercel AI Gateway](https://pydantic.dev/docs/ai/models/openai/#vercel-ai-gateway) | Environment variables only | `VERCEL_AI_GATEWAY_API_KEY` or `VERCEL_OIDC_TOKEN` | `vercel:` |
| [vLLM](https://pydantic.dev/docs/ai/models/openai/#vllm) | Server URL | `VLLM_BASE_URL`; optional `VLLM_API_KEY` | `vllm:` |
| [xAI](https://pydantic.dev/docs/ai/models/xai/) | API key | `XAI_API_KEY` | `xai:` |
| [Z.AI](https://pydantic.dev/docs/ai/models/zai/) | API key | `ZAI_API_KEY` | `zai:` |
