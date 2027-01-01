[← Back to README](../README.md)

# GPU meter

The pill in the top bar, left of the activity pill, shows what the language model and ComfyUI are doing with your GPU. Click it for details; click elsewhere or press Escape to close them.

## The pill

The small bar is GPU memory: blue is the language model, orange is ComfyUI, grey is everything else (the desktop, other programs). The text says what is going on:

| Text | Meaning |
|---|---|
| `LLM 148 tok/s` | The model is writing, at this many tokens per second, all running requests together |
| `LLM reading` | It is reading a prompt or an image and has written nothing yet |
| `LLM 10 tok/s · short of memory` (red) | The model does not fit in GPU memory right now and runs many times slower |
| `ComfyUI rendering` | ComfyUI has work, from Metascan or started in ComfyUI itself |
| `Loading Qwen4 35B-A3B` | The model is being loaded |
| `LLM idle`, `LLM not loaded` | Nothing is asking for it |
| `Training` | Writer training has the GPU |

In a narrow window only the bar shows. With no NVIDIA GPU and no language model loaded there is no pill.

## Short of memory

Windows does not refuse a model that does not fit in GPU memory. It moves part of it to ordinary memory, and the model goes on at a fraction of its speed: on an RTX 5090, Qwen4 35B wrote 10 tokens per second instead of 150. GPU load does not show it; it reads about 94% either way.

The usual cause is ComfyUI, which keeps its models in GPU memory after a render. Metascan asks it to unload them, if it is not rendering:

- before it loads a language model that would not fit beside them
- when a loaded model is short of memory while it is answering, at most once a minute

ComfyUI then loads its models again for its next render. Set `comfy.unload_vlm_during_generation` to `false` to turn this off ([configuration](configuration.md)). **Unload ComfyUI models** in the panel does the same by hand.

Some of a model in system memory is normal while the GPU has room: those are parts the model is not using. The panel then says so, and the pill stays as it is.

## What it costs

A reading every 2 seconds, while a Metascan tab is open or the language model is answering. It reads numbers only, never a prompt or an answer, and nothing is stored: the graph covers the last 5 minutes and starts empty after a restart.

## Other systems

| | Windows | Linux | macOS, or no NVIDIA GPU |
|---|---|---|---|
| Speed and requests | yes | yes | yes |
| GPU memory, load, temperature, power | NVIDIA | NVIDIA | no |
| Short of memory warning | NVIDIA | no: a model that does not fit fails to load | no |

ComfyUI's share needs it to run on the same computer.
