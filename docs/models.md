# Models and providers

TabulaFlow works with hundreds of models across more than 25 cloud and local
providers. It uses a main model for the conversation and a subagent model for
parallel work. Connect a provider once, and TabulaFlow remembers it.

## Connect a model

The first time you run `tabulaflow`, it asks you to connect a model. Choose a
provider, then paste an API key, sign in, or enter a server URL. Providers marked *Set before launch* in the
[provider table](#supported-providers) read credentials from environment
variables instead.

TabulaFlow starts with recommended models when the provider has them, and
otherwise asks you to choose one. Pasted keys are saved for later sessions.

!!! tip "No API key?"
    Choose **OpenAI**, then **Sign in with ChatGPT**. Free and paid ChatGPT
    plans both work.

To work with data only, choose **Explore data without a model**. Run `/config`
at any time to connect a model or switch providers.

## Choose models

Run `/config` to change the models and how they run:

| Setting | Purpose |
| --- | --- |
| Model | Holds the conversation and plans tool use |
| Subagent model | Runs parallel extraction, classification, and other row-wise work |
| Effort, Subagent effort | Reasoning effort, from `minimal` to `xhigh` |
| Max model requests/min | Caps the request rate to stay within provider limits |
| LLM | Turns the model off, keeping data connections and the data explorer |

To switch providers, open a model and choose **Change provider**. To use a model
that is not listed, type its full `provider:model` identifier.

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

## Supported providers

| Provider | In the app | Environment variables | Model prefix |
| --- | --- | --- | --- |
| [Alibaba Cloud Model Studio](https://pydantic.dev/docs/ai/models/openai/#alibaba-cloud-model-studio-dashscope) | API key | `ALIBABA_API_KEY` or `DASHSCOPE_API_KEY` | `alibaba:` |
| [Amazon Bedrock](https://pydantic.dev/docs/ai/models/bedrock/) | Set before launch | AWS credential chain and `AWS_DEFAULT_REGION`, or `AWS_BEARER_TOKEN_BEDROCK` | `bedrock:` |
| [Anthropic](https://pydantic.dev/docs/ai/models/anthropic/) | API key | `ANTHROPIC_API_KEY` | `anthropic:` |
| [Azure OpenAI](https://pydantic.dev/docs/ai/models/openai/#azure-ai-foundry) | Set before launch | `AZURE_OPENAI_API_KEY` and `AZURE_OPENAI_ENDPOINT`; `OPENAI_API_VERSION` for versioned endpoints | `azure:` |
| [Cerebras](https://pydantic.dev/docs/ai/models/cerebras/) | API key | `CEREBRAS_API_KEY` | `cerebras:` |
| [Cohere](https://pydantic.dev/docs/ai/models/cohere/) | API key | `CO_API_KEY` | `cohere:` |
| [Crusoe](https://pydantic.dev/docs/ai/models/crusoe/) | API key | `CRUSOE_API_KEY` | `crusoe:` |
| [DeepSeek](https://pydantic.dev/docs/ai/models/openai/#deepseek) | API key | `DEEPSEEK_API_KEY` | `deepseek:` |
| [Fireworks AI](https://pydantic.dev/docs/ai/models/openai/#fireworks-ai) | API key | `FIREWORKS_API_KEY` | `fireworks:` |
| [GitHub Copilot](https://pydantic.dev/docs/ai/models/github-copilot/) | Set before launch | `GITHUB_COPILOT_API_KEY`, `GITHUB_COPILOT_API_TOKEN`, or `COPILOT_GITHUB_TOKEN` | `github-copilot:` |
| [Google Cloud](https://pydantic.dev/docs/ai/models/google/) | Set before launch | Application Default Credentials with `GOOGLE_CLOUD_PROJECT` and optional `GOOGLE_CLOUD_LOCATION`, or `GOOGLE_API_KEY` for Vertex AI Express Mode | `google-cloud:` |
| [Google Gemini](https://pydantic.dev/docs/ai/models/google/) | API key | `GOOGLE_API_KEY` or `GEMINI_API_KEY` | `google:` |
| [Groq](https://pydantic.dev/docs/ai/models/groq/) | API key | `GROQ_API_KEY` | `groq:` |
| [Hugging Face](https://pydantic.dev/docs/ai/models/huggingface/) | API key | `HF_TOKEN` | `huggingface:` |
| [Kimi (Moonshot AI)](https://www.kimi.com/code/docs/en/kimi-code/membership.html) | Subscription or API key | `MOONSHOTAI_API_KEY`; optional `MOONSHOTAI_BASE_URL` | `moonshotai:` |
| [Mistral](https://pydantic.dev/docs/ai/models/mistral/) | API key | `MISTRAL_API_KEY` | `mistral:` |
| [Nebius AI Studio](https://pydantic.dev/docs/ai/models/openai/#nebius-ai-studio) | API key | `NEBIUS_API_KEY` | `nebius:` |
| [Ollama](https://pydantic.dev/docs/ai/models/ollama/) | Set before launch | `OLLAMA_BASE_URL`; optional `OLLAMA_API_KEY` | `ollama:` |
| [OpenAI](https://pydantic.dev/docs/ai/models/openai/) | ChatGPT sign-in or API key | `OPENAI_API_KEY`, or [`codex login`](https://pydantic.dev/docs/ai/models/openai-codex/) for a ChatGPT subscription | `openai:`, or `openai-codex:` for a ChatGPT subscription |
| [OpenRouter](https://pydantic.dev/docs/ai/models/openrouter/) | API key | `OPENROUTER_API_KEY` | `openrouter:` |
| [OVHcloud AI Endpoints](https://pydantic.dev/docs/ai/models/openai/#ovhcloud-ai-endpoints) | API key | `OVHCLOUD_API_KEY` | `ovhcloud:` |
| [Snowflake Cortex](https://pydantic.dev/docs/ai/models/snowflake/) | Set before launch | `SNOWFLAKE_ACCOUNT` and `SNOWFLAKE_TOKEN` | `snowflake:` |
| [Together AI](https://pydantic.dev/docs/ai/models/openai/#together-ai) | API key | `TOGETHER_API_KEY` | `together:` |
| [Vercel AI Gateway](https://pydantic.dev/docs/ai/models/openai/#vercel-ai-gateway) | Set before launch | `VERCEL_AI_GATEWAY_API_KEY` or `VERCEL_OIDC_TOKEN` | `vercel:` |
| [vLLM](https://pydantic.dev/docs/ai/models/openai/#vllm) | Server URL | `VLLM_BASE_URL`; optional `VLLM_API_KEY` | `vllm:` |
| [xAI](https://pydantic.dev/docs/ai/models/xai/) | API key | `XAI_API_KEY` | `xai:` |
| [Z.AI](https://pydantic.dev/docs/ai/models/zai/) | API key | `ZAI_API_KEY` | `zai:` |

Linked pages cover account setup and provider-specific options. If a required
setting is missing, TabulaFlow names it when the model fails to start.
