# Article brief

Summaries run on this computer. While it is awake it asks Herald Fox for articles that still need a summary, starts one vLLM server, and writes the summary back. It sleeps after three empty checks when you are also away from the keyboard. A magic packet on the Ethernet port wakes it, and polling starts again. Direct calls to the local API still work.

The graphics card is an RTX 4070 SUPER with 12 GB. vLLM sees 11.59 GiB of that. Summaries use `Qwen/Qwen3.5-9B` on port 8002. Page images use `zai-org/GLM-OCR` on port 8001, for English, Spanish, and Chinese. Only one vLLM process may run at a time. The app must stop the idle server, start the one the request needs, do that work, and stop it before the other starts.

The accompanying client is [pilo.local.ai.client](https://github.com/PiloTracer/pilo.local.ai.client) (pizote.extract). It is a Docker app that drops documents, calls `POST /v1/documents` on this computer, and writes the extracted text into a mapped folder. It reaches this API on the LAN or at `https://server.aiepic.app`. The token it uses comes from `python3 -m brief export-client` on this machine.

## One server at a time

Verified on this machine on 29 Nov 2026. CUDA reports 11.59 GiB. The desktop holds about 0.2 GiB.

| Server | When it is the one running | GPU use |
| --- | --- | --- |
| GLM-OCR, port 8001 | `glm-ocr`, context 8192 | about 3.9 GiB |
| Qwen, port 8002 | `qwen3.5-9b`, context 4096 | 11.2 GiB (708 MiB left) |

Starting Qwen while GLM is loaded fails. Free memory was 6.71 GiB and Qwen requires 10.43 GiB at `--gpu-memory-utilization 0.90`. FP8 Qwen stays at 10.28 GiB on the GPU: vLLM skips CPU offload for weights created by online quantization, then dies allocating the next few dozen MiB. The Qwen command below is the one that served a chat completion. It keeps 8 GiB of the BF16 weights in RAM.

Launch scripts, already matching these flags:

- `~/.local/bin/brief-vllm-ocr`
- `~/.local/bin/brief-vllm-main`

User services: `vllm-ocr.service` (port 8001), `vllm-main.service` (port 8002). Ollama is not part of this setup.

```bash
systemctl --user stop vllm-ocr.service vllm-main.service
systemctl --user start vllm-ocr.service    # OCR only
systemctl --user start vllm-main.service   # summaries only
```

The API starts the server a call needs and stops the other one first. `POST /v1/articles`, `POST /v1/summarize`, and `POST /v1/chat/completions` use port 8002. `POST /v1/ocr` uses port 8001. Ollama is stopped before either start. Both servers stay stopped while there is no job.

Partner articles come from `GET /v1/partner/articles` on each saved endpoint. `processing=parsed` and `processing=new` are summaries. `processing=summarized` only needs the page text. Save an endpoint with:

```bash
python3 -m brief endpoints add --name herald --url https://heraldfox.com --token "$KEY"
```

The key needs `articles:read` and `articles:write`. A summary written there shows on the public channel page. Nothing is polled until that file exists. `python3 -m brief endpoints list` prints names and URLs only.

## On this computer

Open http://127.0.0.1:8788 or launch **Article Brief** from the app menu. The first visit asks you to create a username and password. The form is a normal login form, so the browser can save it. After you sign in, the Login panel on the queue page changes the username, the password, or both. Leave the new password blank to keep the current one. That login is only for this page. The API token for other servers is separate and stays out of the browser.

## From a website or server

Pilo News can keep calling an OpenAI-compatible chat endpoint. Point it here:

```
AI_BASE_URL=https://THIS_HOST:PORT/v1
AI_API_KEY=the token in the client bundle
AI_MODEL=qwen3.5-9b
```

That path is `POST /v1/chat/completions`. Pilo News already sends the title and excerpt and expects the plain-text summary back.

When the server has a URL, or the full article, call `POST /v1/articles` instead. Send one of:

```json
{"url": "https://publisher.example/story"}
```

```json
{"title": "Harbor ferry adds a sailing", "url": "https://publisher.example/story", "content": "full article text", "publisher": "North Line"}
```

The reply has the components Pilo News stores: `title`, `url`, `publisher`, `published_at`, `language`, `excerpt`, and `summaries.en` plus `summaries.es`. `title` is a rewrite of the headline: the wording changes, and the facts stay those of the original headline and the article. Each summary is continuous prose in the story's facts only. A short summary is enough. A longer one is kept.

To read text from a scan, send `POST /v1/ocr`:

```json
{"image": "<base64 png or jpeg>", "task": "text"}
```

`task` may be `text`, `table`, or `figure`. The reply is `{"text": "...", "model": "glm-ocr"}`.

```bash
python3 -m brief export-client
```

Copy `~/.config/brief/remote-bundle` to the server, then:

```bash
python3 client.py --url "https://example.com/story"
python3 client.py --file article.txt --title "The headline"
```

Run that from the site's backend. The token is a password; do not put it in browser JavaScript. Allow about 90 seconds for the computer to wake, then longer when both languages are generated.

## Sleep and wake

Another program decides when to suspend by reading the work state. Poll either of these:

- `GET http://127.0.0.1:8788/v1/state` from this computer (no token)
- `GET https://<lan-or-public>:PORT/v1/state` with the Bearer token

The same document is written to `~/.config/brief/state.json`.

`state` is one of:

- `preparing` — a model is loading or warming up
- `working` — a summary, OCR, or chat call is in progress
- `completed` — the last call finished; `idle_in_seconds` counts down a 45 second settle window
- `idle` — no work is in flight

`interrupt_ok` is true only for `idle`. `sleep_ok` is true when the work state is `idle`, three polls in a row found nothing (`sleep_armed`), and the desk, GPU, boot, and wake gates are clear. The built-in sleeper uses `sleep_ok`. Three empty polls do not suspend the computer while you are using it.

A summary request wakes the computer over the Ethernet port.

```bash
python3 -m brief stay-awake    # pause auto-sleep for 6 hours
python3 -m brief allow-sleep
python3 -m brief status
python3 -m brief doctor
```

In the BIOS, Wake-on-LAN must be enabled and ErP / deep power saving must be off, or the Ethernet port has no power during sleep.

## Everyday commands

```bash
python3 -m brief status
python3 -m brief endpoints list
python3 -m brief update-model
python3 -m brief rotate-token
python3 -m brief stop
python3 -m brief start
```

`rotate-token` invalidates the previous server bundle. Export a new one and copy it across.

`update-model` prints the vLLM ids (`qwen3.5-9b`, `glm-ocr`). It does not download or start a server.

## Router

The service asks the home router to forward one TCP port and UDP port 9. The mapping stays on the router while this computer sleeps. `python3 -m brief doctor` reports whether that worked.

If it did not, open http://192.168.100.1 and add two port mappings to this computer's LAN address (shown by `status`):

- TCP, external port = the API port from `status`, internal port = the same number
- UDP, external port 9, internal port 9

Also reserve this computer's DHCP address so it stays `192.168.100.5`.

There is no always-on second computer on this network. A tunnel program on this PC would die during sleep, so wake depends on the router forwarding those ports to the Ethernet card.

## Security

The public API is HTTPS with a long token. vLLM listens only on this computer, one model at a time. The page at port 8788 is only on localhost.
