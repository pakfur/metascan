[← Back to README](../README.md)

# Using Metascan's language model from other tools

Metascan runs a `llama-server` for tagging and prompt writing. It starts and stops as needed, on a different port each time, so other programs should not connect to it directly. The proxy gives them one fixed, OpenAI-compatible address, and Metascan loads the model when a request arrives.

## Set up

1. In **Config → Models**, turn on **External tools**. It is off by default. The setting belongs to the open library.
2. In your tool, add an "OpenAI-compatible" provider:

| Setting | Value |
|---|---|
| Base URL | `http://localhost:8700/api/llm/v1` (your port, if you changed it) |
| API key | Anything, unless you set `METASCAN_API_KEY`; then that key |
| Model name | `general` (the "Tagging & chat" model) |
| Context size | The number shown under **External tools** |
| Thinking | On or off, as you like |
| Request timeout | At least 5 minutes: the first request may have to load the model |

`GET /models` and `POST /chat/completions` are supported, with streaming, images, tool calls and structured output. There are no embeddings or legacy completions.

## Model name

`general` and `writer` follow the models chosen in **Config → Models**, so they keep working when you change model. The model's own id (such as `qwen4-35b-a3b-q4`) works while a role uses it. Any other name is a 404: a tool cannot make Metascan load another model.

## Context size

The size is fixed when the server starts, and a request cannot raise it. The default is 8,192 tokens per request with Qwen4 35B; raise it with **Config → Models → Context size**, which lists the sizes your GPU can hold and the memory each one adds (32,768 costs Qwen4 about 2.4 GB). A loaded model restarts with the new size once it is idle. The setting needs an NVIDIA GPU; elsewhere the model's own size is used. It also applies to the prompt writer, as far as that model fits. The size covers the whole conversation plus the answer, thinking included. Set the tool to this number so that it trims its history in time; a longer request fails with `exceed_context_size_error`. `GET /models` reports it as `context_length`.

## Thinking

Thinking is off unless the request turns it on. These spellings all work: `chat_template_kwargs.enable_thinking`, `enable_thinking`, `think`, `thinking`, `reasoning` and `reasoning_effort` (`none` means off; `low` and `high` are passed on, any other level uses the model's default effort). The thoughts arrive in `reasoning_content`. It has an effect only with a model that can think: Qwen4 does, the Qwen3-VL models do not.

Leave thinking off for structured output (`response_format`, grammars), because llama.cpp does not reliably enforce the format while the model thinks.

## Sharing the GPU

- Tagging pauses while a tool's request runs, and for a short time after it.
- While ComfyUI renders or a prompt writer trains, a request that would have to load the model gets a 503 with `Retry-After`. Starting a render can also unload the model and end a request that is running.
- After its first request the model stays in GPU memory until something unloads it.

## Who can use it

Without `METASCAN_API_KEY`, only programs on this PC can, and web pages from other sites are refused. Programs in WSL2 or Docker usually count as other machines. To allow those, set `METASCAN_API_KEY`. The key then applies to the whole Metascan API, the web UI included.

Metascan does not log what tools send or receive.
