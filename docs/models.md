# Models and providers

TabulaFlow works with hundreds of models across more than 25 cloud and local
providers. It uses a main model for the conversation and a subagent model for
parallel work. Connect a provider once, and TabulaFlow remembers it.

## Connect a model

The first time you run `tabulaflow`, it asks you to connect a model. Choose a
provider:

- **API key providers**: paste a key, or use one already set in your
  environment. Providers with a key in your environment are marked
  *key detected*.
- **ChatGPT subscription**: choose OpenAI, then **Continue with ChatGPT
  subscription**, and sign in through your browser.
- **Kimi**: choose a Kimi subscription or Moonshot API connection, then paste
  its key.
- **vLLM**: enter the server URL. TabulaFlow finds the models it serves.
- **Cloud and local providers** such as Amazon Bedrock, Azure OpenAI, and
  Ollama: set their [environment variables](#supported-providers) before
  launching.

TabulaFlow starts with recommended models when the provider has them, and
otherwise asks you to choose one. Pasted keys are saved for later sessions in
`~/.tabulaflow/credentials.json`, readable only by you.

To use TabulaFlow without a model, choose **Explore data without a model**. You
can still connect data sources and browse them in the data explorer. Run
`/config` at any time to connect a model or switch providers.

!!! note "vLLM tool calling"
    TabulaFlow relies on automatic tool calling. Follow the
    [vLLM tool-calling guide](https://docs.vllm.ai/en/stable/features/tool_calling/)
    to configure it for your model.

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
produce reliable structured output.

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

| Provider | Prefix | Credentials |
| --- | --- | --- |
| [OpenAI](https://pydantic.dev/docs/ai/models/openai/) | `openai:` | `OPENAI_API_KEY` |
| [Anthropic](https://pydantic.dev/docs/ai/models/anthropic/) | `anthropic:` | `ANTHROPIC_API_KEY` |
| [Google Gemini](https://pydantic.dev/docs/ai/models/google/) | `google:` | `GOOGLE_API_KEY` or `GEMINI_API_KEY` |
| [OpenRouter](https://pydantic.dev/docs/ai/models/openrouter/) | `openrouter:` | `OPENROUTER_API_KEY` |
| [DeepSeek](https://pydantic.dev/docs/ai/models/openai/#deepseek) | `deepseek:` | `DEEPSEEK_API_KEY` |
| [xAI](https://pydantic.dev/docs/ai/models/xai/) | `xai:` | `XAI_API_KEY` |
| [Groq](https://pydantic.dev/docs/ai/models/groq/) | `groq:` | `GROQ_API_KEY` |
| [Mistral](https://pydantic.dev/docs/ai/models/mistral/) | `mistral:` | `MISTRAL_API_KEY` |
| [Together AI](https://pydantic.dev/docs/ai/models/openai/#together-ai) | `together:` | `TOGETHER_API_KEY` |
| [Hugging Face](https://pydantic.dev/docs/ai/models/huggingface/) | `huggingface:` | `HF_TOKEN` |
| [Fireworks AI](https://pydantic.dev/docs/ai/models/openai/#fireworks-ai) | `fireworks:` | `FIREWORKS_API_KEY` |
| [Cohere](https://pydantic.dev/docs/ai/models/cohere/) | `cohere:` | `CO_API_KEY` |
| [Cerebras](https://pydantic.dev/docs/ai/models/cerebras/) | `cerebras:` | `CEREBRAS_API_KEY` |
| [Alibaba Cloud Model Studio](https://pydantic.dev/docs/ai/models/openai/#alibaba-cloud-model-studio-dashscope) | `alibaba:` | `ALIBABA_API_KEY` or `DASHSCOPE_API_KEY` |
| [Kimi (Moonshot AI)](https://www.kimi.com/code/docs/en/kimi-code/membership.html) | `moonshotai:` | `MOONSHOTAI_API_KEY`; optional `MOONSHOTAI_BASE_URL` |
| [Nebius AI Studio](https://pydantic.dev/docs/ai/models/openai/#nebius-ai-studio) | `nebius:` | `NEBIUS_API_KEY` |
| [Z.AI](https://pydantic.dev/docs/ai/models/zai/) | `zai:` | `ZAI_API_KEY` |
| [Crusoe](https://pydantic.dev/docs/ai/models/crusoe/) | `crusoe:` | `CRUSOE_API_KEY` |
| [OVHcloud AI Endpoints](https://pydantic.dev/docs/ai/models/openai/#ovhcloud-ai-endpoints) | `ovhcloud:` | `OVHCLOUD_API_KEY` |
| [OpenAI Codex](https://pydantic.dev/docs/ai/models/openai-codex/) | `openai-codex:` | ChatGPT subscription signed in with `codex login`; in the app, sign in under OpenAI |
| [Amazon Bedrock](https://pydantic.dev/docs/ai/models/bedrock/) | `bedrock:` | AWS credential chain and `AWS_DEFAULT_REGION`, or `AWS_BEARER_TOKEN_BEDROCK` |
| [Azure OpenAI](https://pydantic.dev/docs/ai/models/openai/#azure-ai-foundry) | `azure:` | `AZURE_OPENAI_API_KEY` and `AZURE_OPENAI_ENDPOINT`; `OPENAI_API_VERSION` for versioned endpoints |
| [Google Cloud](https://pydantic.dev/docs/ai/models/google/) | `google-cloud:` | Application Default Credentials with `GOOGLE_CLOUD_PROJECT` and optional `GOOGLE_CLOUD_LOCATION`, or `GOOGLE_API_KEY` for Vertex AI Express Mode |
| [GitHub Copilot](https://pydantic.dev/docs/ai/models/github-copilot/) | `github-copilot:` | `GITHUB_COPILOT_API_KEY`, `GITHUB_COPILOT_API_TOKEN`, or `COPILOT_GITHUB_TOKEN` |
| [Vercel AI Gateway](https://pydantic.dev/docs/ai/models/openai/#vercel-ai-gateway) | `vercel:` | `VERCEL_AI_GATEWAY_API_KEY` or `VERCEL_OIDC_TOKEN` |
| [Snowflake Cortex](https://pydantic.dev/docs/ai/models/snowflake/) | `snowflake:` | `SNOWFLAKE_ACCOUNT` and `SNOWFLAKE_TOKEN` |
| [Ollama](https://pydantic.dev/docs/ai/models/ollama/) | `ollama:` | `OLLAMA_BASE_URL`; optional `OLLAMA_API_KEY` |
| [vLLM](https://pydantic.dev/docs/ai/models/openai/#vllm) | `vllm:` | `VLLM_BASE_URL`; optional `VLLM_API_KEY` |

Linked pages cover account setup and provider-specific options. If a required
setting is missing, TabulaFlow names it when the model fails to start.
