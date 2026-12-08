# Context

Last checked: 7 Dec 2026, 19:36 (UTC-6), on this computer.

Read this file at the start of a session. After you change services, models, ports, units, or the public path, update **Live snapshot** and **Next work** before you finish. Keep secrets out of this file. The token, key, and certificate stay in `~/.config/brief/`.

## What this is

Article brief is a local summarizer for [Pilo News](/media/admin/Data/Projects/pilo-news). This computer runs the model. A website or another server calls one HTTPS command. The computer sleeps when the desk is idle and a magic packet on the Ethernet port wakes it.

The owner is LogicBison. The project lives at `/media/admin/Data/Projects/local-ai`. Settings, the TLS certificate, and the remote client bundle live under `~/.config/brief/` because they must stay off the Data disk. Repo status is in **Repo status** below.

## Decisions that stay

- The card is an RTX 4070 SUPER with 12 GB (12282 MiB). CUDA reports 11.59 GiB. Treat any “16 GB” note as wrong.
- One model server at a time. Summaries use Strata (`strata-main.service`, Inkling-2-Mini SQ-10 on port 8090). OCR uses vLLM (`vllm-ocr.service`, `glm-ocr` on port 8001). Starting one stops the other, and also stops the old `vllm-main` Qwen unit. Qwen3.5-9B with 8 GiB of weights in RAM ran at about 1.2 tokens per second and is no longer the summary server.
- Summaries are for Pilo News: English and Spanish, continuous prose, at least 80 characters, facts from the source only. Sentence count does not reject a draft. The model is told, in the system prompt and again in the rules, to write fewer than 450 characters. A voice rewrite that brings a longer draft under that length replaces the draft. The checker does not measure that limit, so a longer summary is kept. The first sentence may be up to 100 words. A digit is required only when the title or the first 500 characters contain one. Herald Fox stores a summary up to 4,000 characters and does not run this checker. Past that store limit, whole sentences are kept and the tail is left off so the save still happens. The local checker is `check_summary` in `brief/article.py`. Before it, a decimal is rewritten (`4 point 2` in English, `4,2` in Spanish) and an abbreviation period is removed (`U.S.` becomes `US`, `EE.UU.` becomes `Estados Unidos`). A company name that appears in the article may keep `.com`, `.net`, or `.org`. `http`, `https`, and `www` still fail, and so does a domain the article does not contain. A period inside that name, as in `IDScan.net` or `ID.me`, is not a sentence break. Two sentences under eight words are joined into one sentence instead of rejecting the draft. A stock phrase that is already written in the article is kept. Any other stock phrase is named in the retry. A headline copied into the draft is removed, and the retry quotes that headline. A passing draft then gets a voice pass. The rewrite replaces the draft when it still passes the checker and keeps at least four fifths of the draft. A draft longer than 450 characters may also be replaced by a rewrite of 450 characters or fewer. The headline is rewritten in the article's language. The new title must differ from the original: the same words, or one headline inside the other, is rejected, and so is a paste of the opening sentence. When the model leaves the original headline at the front and at least four words follow it, that leading copy is removed and the rest is kept if it passes. A second headline glued on without a space is tried on its own. Each of the four title tries is written to the log. It may use only people, places, numbers, dates, and causes already in the headline or the article. The PATCH sends that title with the summary. A title that fails `check_title` is not saved. A title that passes is saved even when the summary or the excerpt fails. Herald Fox rejects an empty string, so a failed summary or excerpt is omitted. A title with no summary is partial, and that row keeps **Retry this**. A passing summary is sent, and the article is then complete. The failed summary is tried three more times, and a failed title is tried three more times without generating the summary again. The title prompt aims for about 180 characters. A longer headline is kept. A period in `Corp.`, `U.S.`, `Jan.`, `EE. UU.`, a decimal, or a name such as `GL.iNet` is not a second sentence. A second headline glued on after a year, as in `2027DOJ`, is tried on its own. An excerpt may be one or two sentences; a third sentence glued on is left off, and an explanation of the task is rejected. A page-text HTTP 404 is not shown as Not Found when the article is still there: stored page text is used immediately, and otherwise the passing title is saved as partial. A missing article is reported as “Herald Fox has no article with this id”. Those tries do not read Herald Fox again except for that one re-read. If a title or excerpt still fails, the article is tried again after 2 minutes.
- Only articles published within `ARTICLE_MAX_AGE_DAYS` (3) are summarized or given text. An article with no date is still eligible. A failed summary inside the window is tried again after 2 minutes. **Retry this** on a failed row runs that article once even if it is cooling or older than 3 days.
- The queue summarizes fresh `source_text` (`ok`, origin `feed` or `page`) or stored content. A missing page is one `POST .../source-text?defer=true`. `202` waits until `Retry-After` or `source_text_next_attempt_at`. Expired text is asked again only when the last error is not a refusal. The PATCH sends `title`, `summary`, `summary_language`, and `expected_revision`. The title is the rewritten headline. A summary already stored is left in place. This computer does not download the publisher page.
- The public page is the API. The page on port 8788 is localhost only. It has its own username and password in `~/.config/brief/login.json` (hash only). The browser may save that login, and it can be changed from the page. The API token is a different password and stays out of browser JavaScript.
- Pilo News stays on its current provider until this computer answers from the internet. Do not edit that repo until LogicBison says the endpoint is reachable.
- Flutter was considered and dropped. Callers are websites, so the interface is HTTP.
- Ollama is installed and stopped. Summaries are Strata. OCR is vLLM. The API starts one unit per job and stops it when sleep arms. See **Live snapshot**.

## Hardware and host

| Item | Value |
| --- | --- |
| OS | Pop!_OS 22.04 LTS, kernel 7.0.11-76070011-generic |
| User | `admin`, uid 1000, linger enabled, sudo asks for a password |
| GPU | NVIDIA GeForce RTX 4070 SUPER, driver 580.159.03, compute 8.9 |
| RAM | 78 GiB |
| Python for the API | `/usr/bin/python3` 3.10 |
| vLLM | `~/.local/share/brief-vllm`, version `0.34.1rc1.dev346+g6d779a4ff` (uv, CPython 3.12). Nightly wheel index `https://wheels.vllm.ai/nightly`. FlashInfer is off (no nvcc or ninja). |
| Ollama | `~/.local/bin/ollama`, user unit, API `127.0.0.1:11434` |
| Desktop | pop:GNOME, X11. Cursor holds a sleep inhibitor, so the sleeper uses `systemctl suspend -i`. |

## Network and wake

| Item | Value |
| --- | --- |
| Active path | Ethernet `enp4s0`, connection **Cableado**, `192.168.100.5/24`, gateway `192.168.100.1`, metric 100. MAC `d8:5e:d3:6f:6e:50`. |
| Wi-Fi | `wlp5s0`, connection **Rebeca**, `192.168.101.62/24`, gateway `192.168.101.1`, metric 600. MAC `24:2f:d0:66:5f:09`. |
| Address the API reports | `lan_facts()` follows the default route, so it reports `enp4s0` / `192.168.100.5` / `d8:5e:d3:6f:6e:50`. |
| Wired address when Cableado is connected | `192.168.100.5/24`, gateway `192.168.100.1`. The gateway is a Huawei HG8145X6. The login in use is `root`. |
| Public API port | TCP `31281`, chosen at setup and stored in `config.env` |
| Wake | UDP port 9, magic packet, aimed at the Ethernet MAC `d8:5e:d3:6f:6e:50`. The Wi-Fi MAC is not the wake target. |
| Root hook | Installed 30 Nov 2026. The card supports `pumbg`. The repo script, `enable_wol()`, and the hook on disk `/usr/lib/systemd/system-sleep/brief-wol` request magic packet only (`ethtool wol g`). Udev rule `/etc/udev/rules.d/99-brief-wol.rules`. PCI wakeup is `enabled` on `enp4s0`. NetworkManager profile Cableado stores `802-3-ethernet.wake-on-lan: magic`. The live `Wake-on` flag was not readable without root. |
| BIOS | Wake-on-LAN must be on and ErP / deep power saving must be off, or the Ethernet port has no power in sleep. Not confirmed from the OS. |
| UPnP | The HG8145X6 does not answer SSDP. |
| Router WAN | `1_INTERNET_R_VID_157` is Connected at `10.47.174.121`, VLAN 157. `2_VOIP_R_VID_158` is `10.55.48.91`. Both are private. Outbound traffic from this PC is seen on the internet as `190.113.115.127`, which belongs to Telecable, not to this router. |
| Public reach | A forward on the HG8145X6 still cannot receive a phone on mobile data. The ISP's NAT is in front of `10.47.174.121`. `cloudflared.service` publishes `https://server.aiepic.app` to the local API on this computer. That name stops answering when this computer sleeps. |
| DHCP reservation | The ONT lists `pop-os` at `192.168.100.5`, MAC `d8:5e:d3:6f:6e:50`, online on LAN1. A second `pop-os` at `192.168.100.3` (`30:56:0f:07:a2:91`) is a different device. |

There is no always-on second computer on this LAN. A tunnel on this PC would die during sleep. Wake from the internet needs a public address on `1_INTERNET_R_VID_157`. Until then a magic packet has to be sent from inside `192.168.100.0/24`.

## Models

Verified on this machine on 29 Nov 2026. The desktop holds about 0.7 GiB. At close on 30 Nov 2026 the GPU reported 692 MiB used and 11174 MiB free.

| Role | Weights | Served name | Port | When it is the one running |
| --- | --- | --- | --- | --- |
| OCR | `zai-org/GLM-OCR` | `glm-ocr` | 8001 | about 3.9 GiB, context 8192 |
| Summaries | Inkling-2-Mini SQ-10, via Strata | `inkling-2-mini-sq-10` | 8090 | About 10 GB on the card, context 8192. A 2 Dec 2026 probe wrote at 59 tokens/s. |

Launch scripts, already matching those flags:

- `~/.local/bin/brief-vllm-ocr`
- `~/.local/bin/brief-vllm-main` (old Qwen server, not used for summaries)
- `~/.local/bin/brief-strata`

Both scripts and both user units set `TORCHINDUCTOR_CACHE_DIR=$HOME/.cache/brief/torchinductor`, `TRITON_CACHE_DIR=$HOME/.cache/brief/triton`, `TORCHINDUCTOR_USE_STATIC_CUDA_LAUNCHER=0`, and `TORCHINDUCTOR_BUNDLE_TRITON_INTO_FX_GRAPH_CACHE=0`. The static launcher was reloading `.cubin` files by a hash that the compile had not written, and `POST /v1/documents` returned HTTP 500. With the launcher off, a cold OCR start on 1 Dec 2026 wrote `~/.cache/brief/triton/WI5UBNWXDR6FFZ6VXPSEDFY5KBDCB2VRV7BCQFUVENTJBHXAXYBA/triton_poi_fused_4.cubin` and the document call returned HTTP 200.

User units: `strata-main.service`, `vllm-ocr.service`, `vllm-main.service`. All three are disabled until a job starts one. Strata’s model files are under `~/.local/share/strata/`. Hugging Face cache still holds `Qwen/Qwen3.5-9B`, `zai-org/GLM-OCR`, and a failed earlier download `QuantTrio/Qwen3.5-9B-AWQ` (that AWQ build OOM’d; do not serve it).

Ollama still has `qwen3.5:9b` (6.6 GB) and `glm-ocr:q8_0` (1.8 GB). Those tags use a colon. The vLLM served names use a hyphen and have no tag. A request fails if the model id does not match the server that is up.

Earlier models, removed from the working path: `gemma4:12b`, `seriouswebby/paddleocr-vl-1.6`. GLM-OCR’s useful languages here are English, Spanish, and Chinese.

## Live snapshot

Checked 7 Dec 2026, 19:36 (UTC-6), with `systemctl --user` and `GET /healthz`. `brief-api` was restarted at 19:36:28 so a passing title is saved when the summary or the excerpt fails. Sleep is not armed. `GET /healthz` returned `{"ok": true, "state": "preparing", "sleep_ok": false}` just after the restart.

| Unit | Enabled | State |
| --- | --- | --- |
| `ollama.service` | disabled | **inactive**, port 11434 closed |
| `brief-api.service` | enabled | **active**, started 19:36:28, `127.0.0.1:8788` and `0.0.0.0:31281` |
| `brief-idle.service` | enabled | **active**, started 10:58:44 |
| `strata-main.service` | disabled | **active**, started 16:18:41, `inkling-2-mini-sq-10` on 8090. GPU 10062 MiB used, 1804 MiB free. |
| `vllm-ocr.service` | disabled | **inactive**, port 8001 closed |
| `vllm-main.service` | disabled | **inactive**, port 8002 closed. Old Qwen server. |

`~/.config/brief/config.env` (token omitted):

```
MODEL=inkling-2-mini-sq-10
OCR_MODEL=glm-ocr
IDLE_MINUTES=15
PORT=31281
VLLM_URL=http://127.0.0.1:8090/v1
OCR_URL=http://127.0.0.1:8001/v1
ARTICLE_MAX_AGE_DAYS=3
```

`~/.config/brief/endpoints.json` is mode `0600` and has one endpoint, name `herald`, base `https://heraldfox.com`. The key is in that file. Do not copy it here.

`GET /healthz` returned `{"ok": true, "state": "preparing", "sleep_ok": false}` at 19:36, just after the restart. The model is `inkling-2-mini-sq-10` on port 8090. Default route is Ethernet `enp4s0` via `192.168.100.1`. This computer is not reachable from the internet. The Cloudflare tunnel is a separate path.

The queue reads `GET /v1/desks` and takes one eligible article from each desk, then continues the circle on the next pass (`~/.config/brief/desk-turn.json`). A desk is taken only when the page text is already stored. A missing, paced, or failed page is not queued. The stored article is summarized and the headline is rewritten with that summary. Logged passes: 16:18 manufacturing, energy, digital-technology, stem-cell, behavioral-health; 16:20 education, cybersecurity, health-medicine, manufacturing; 16:21 stem-cell, education, cybersecurity, health-medicine, energy. Inside the 3-day window, digital-technology had no `source_text=ok` (13 paced failures, 5 pending). The 16:18 pass moved one of those from failed to pending. It is still paced. The title and summary are written when the page text arrives. A saved story is not on the channel front page unless it is among the highest-scored items. Its page is `https://{channel}.heraldfox.com/{es/}article/{id}`.

The local page shows the step, the model line, pause, stop, and retry on the Queue tab. The login form is on its own tab. The Queue tab keeps the last 100 articles pulled, one row per article with the latest result, and draws 10 at a time as the list scrolls. **Stop** unloads the model immediately. **Pause** lets the current article finish. Each row has the channel, language, publisher, date, and the Herald Fox URL. A failed row has **Retry this**, which stays **Queued** until that retry finishes. The paste box was removed. `POST /v1/retry` and `python3 -m brief retry` still clear the cooldown. The page asks for a login. Pause, retry, and force on the page require that session. `GET /healthz` and `GET /v1/state` on this computer stay open.

## How a request moves

1. Remote client (`brief/client.py`) sends a Wake-on-LAN packet, waits up to about 90 seconds, then `POST /v1/articles`.
2. `brief/server.py` takes one job lock (300 second wait), writes `~/.config/brief/busy`, and holds `systemd-inhibit` for the call.
3. The queue reads `GET /v1/desks` and takes one article from each desk that already has stored text, before any desk gets a second. A page that is still missing or paced is not queued. This computer does not download the publisher URL. `brief/extract.py` remains for tests and for `POST /v1/articles` from the remote client.
4. `brief/article.py` asks Strata for the article’s language. The request carries the checker rules: spoken voice, rhythm, banned words, and the other gates. One retry on a failed rule, then a voice pass if the draft passes. The voice pass gets the same rules.
5. `brief/summarize.py` posts OpenAI chat completions to `VLLM_URL` (summaries, now Strata on 8090) or `OCR_URL` (images, vLLM on 8001). Thinking is off (`enable_thinking: false`).
6. `brief/jobs.py` calls `brief/engines.py`, which stops Ollama and the other model unit, including the old `vllm-main` unit, then starts the one this call needs.
7. `brief/activity.py` publishes `preparing`, `working`, `completed` (45 second settle), then `idle`. `brief/queue.py` polls partner endpoints while `idle`. `brief/idle.py` suspends only when `sleep_armed` is true and the desk gates pass: desk idle for `IDLE_MINUTES` (15), GPU under 50%, no stay-awake file, 10 minutes after boot, 3 minutes after wake.

## HTTP API

Local page: `http://127.0.0.1:8788` with its own login (`~/.config/brief/login.json`). Public: `https://<host>:31281` with `Authorization: Bearer <token>`.

| Method and path | Who calls it | Body | Reply |
| --- | --- | --- | --- |
| `GET /healthz`, `GET /v1/state` | Sleeper, client wake check | — | Work state. `/healthz` is a short form. Open on this computer without the page login. |
| `POST /login`, `POST /account`, `POST /logout` | Local page | form fields `username`, `password`, `password_again`, `current_password` | Session cookie. Localhost only. `/account` creates the login, then changes it. |
| `POST /v1/articles` | Remote client | `url` and/or `content`/`text`, optional title, publisher, `languages` | `title`, `url`, `publisher`, `published_at`, `language`, `excerpt`, `summaries.en`, `summaries.es`, `summary_status` |
| `POST /v1/pause` | Local page | optional `{"paused": true}` | Holds or resumes the queue. The article already running finishes. Localhost only, and only with the page session. |
| `POST /v1/stop` | Local page | optional `{"stopped": true}` | Stops the queue now, aborts the summary in progress, and unloads the model. Resume runs the interrupted article again. Localhost only, and only with the page session. |
| `POST /v1/force` | Local page | `{"id": "<article id>"}` | Runs that article once, ahead of the queue. Localhost only, and only with the page session. |
| `POST /v1/chat/completions`, `POST /chat/completions` | Current Pilo News worker | OpenAI messages. `stream` is rejected. | OpenAI chat completion. Model id in the reply is `settings.model`. |
| `POST /v1/ocr` | Callers with a scan | base64 `image`, `task` of `text`, `table`, or `figure` | `{text, task, model, elapsed_ms}`. Image cap 8 MB, body cap 12 MB. Starts GLM-OCR and stops Qwen. |
| `POST /v1/documents` | A remote caller with a file | base64 `file`, `filename`, required `mode` of `stir`, `force`, or `slow`, optional `task`, optional `summarize` | `stir` waits until the article already on the GPU finishes and does not start the next one. `slow` waits until the work state is `idle`. `force` stops that summary, leaves the article to run again, and extracts now. The reply is one `text` field. Word, OpenDocument, HTML, and plain text are read directly. Other Office files are converted first. A PDF keeps its own words and inserts picture text in reading order. An ODT picture is inserted where it sits in the file. A Word picture is still appended after the body. Raster images Pillow opens are read with GLM-OCR, at most 8. No file-size cap. The call may run for 2 hours. `summarize: true` then switches to Qwen. HEIC is not supported. |
| `POST /v1/summarize` | Older local shape | `text` or `url`, `length`, `format` | `{summary, model, chunks, elapsed_ms}` |

Pilo News today posts `{ai_base_url}/chat/completions` (`apps/api/src/news_api/articles/infrastructure/ai_client.py`). Its checker is `validate_summary`. `check_summary` is looser on the three limits in **Decisions that stay**. Prompts live in `apps/api/config/prompts/en.json` and `es.json`. Defaults there still point at DeepSeek. When the public path works, Pilo should use:

```
AI_BASE_URL=https://THIS_HOST:31281/v1
AI_API_KEY=<token from the client bundle>
AI_MODEL=qwen3.5-9b
```

`python3 -m brief export-client` writes `~/.config/brief/remote-bundle` (`client.py`, `cert.pem`, `brief.env`). Copy that folder to the other server. `rotate-token` invalidates the previous bundle.

## Code map

| File | Role |
| --- | --- |
| `brief/__main__.py` | CLI: setup, start, stop, status, doctor, endpoints, export-client, config, stay-awake, allow-sleep, self-test, call. Does not enable Ollama. |
| `brief/config.py` | `~/.config/brief/config.env`. Defaults `MODEL=inkling-2-mini`, `OCR_MODEL=glm-ocr`, summary URL on 8090, OCR URL on 8001. `ensure()` does not replace a key that is already set. The live file uses `MODEL=inkling-2-mini-sq-10`. |
| `brief/server.py` | Local HTTP and public HTTPS. Starts the poll thread. The page login and `POST /v1/retry`, `/v1/pause`, `/v1/stop`, and `/v1/force` are localhost only. Those four require the page session. |
| `brief/standing.py` | Headline, model line, and the last results shown on the local page. |
| `brief/jobs.py` | The one job lock, shared by HTTP and the poll. |
| `brief/engines.py` | Start and stop `strata-main`, `vllm-ocr`, the old `vllm-main`, and Ollama. One model at a time. |
| `brief/queue.py` | Herald Fox partner poll, one article per desk, source-text fetch, outbox, pause, and force retry. |
| `brief/summarize.py` | OpenAI client for vLLM. A GPU error restarts the vLLM unit that is current. |
| `brief/article.py` | Pilo-shaped summary and the store gates. |
| `brief/extract.py` | HTML to text, URL fetch, SSRF guard. |
| `brief/activity.py` | Work state machine and `state.json`, including `sleep_armed` and `empty_polls`. |
| `brief/idle.py` | Desk and GPU checks. Suspends only when the file says sleep is armed. Does not start a model after wake. |
| `brief/client.py` | Remote caller. Wake, retry, `POST /v1/articles`. |
| `brief/upnp.py` | SSDP and port maps for TCP `PORT` and UDP 9. |
| `brief/auth.py` | Local page login. Scrypt hash and session cookie in `~/.config/brief/login.json`. Not the API token. |
| `static/index.html` | Local queue page. Pause, retry, one row per article, Herald Fox URL, **Retry this** on a failure, and the form that changes the login. No paste box. |
| `static/login.html` | Create-login and sign-in forms. Real form posts so the browser can save the password. |
| `install-wol.sh` | Root Wake-on-LAN hook. Installed. |
| `README.md` | Operator notes. Matches the vLLM one-server layout. |

`python3 -m brief self-test` covers the magic packet, HTML extract, SSRF guard, chunking, bearer check, the local login, `check_summary`, and the partner poll against `brief/fixture.py`. It does not call a model.

## Sleep rules

`state` is `preparing`, `working`, `completed`, or `idle`. `interrupt_ok` is true only for `idle`. `sleep_ok` also requires `sleep_armed` (three empty polls) plus the desk and the GPU. `stay-awake` pauses auto-sleep for 6 hours (`python3 -m brief stay-awake` / `allow-sleep`). Poll `GET /v1/state` or read `~/.config/brief/state.json`. The sleeper recomputes the desk gates and does not trust a stale file older than two minutes.

## Next work

1. The desk cycle takes an article only when Herald Fox has already stored the page text. A missing or paced page is not queued. A login wall, paywall, robots refusal, proprietary source, or a rate limit of a week or longer stays failed until **Retry this**. Do not download the publisher page from this computer.
2. The prompt tells the model to write a summary of fewer than 450 characters. The local checker does not count sentences and does not reject a summary for being long, including one past 450 characters. It still requires a finished sentence, a spoken shape, and facts from the source. Herald Fox stores up to 4,000 characters. Do not restore Pilo’s `validate_summary` limits, and do not add a 450-character check after the model replies, unless LogicBison says those summaries must pass that checker.
3. `POST /v1/documents` reads documents and images. Callers use `https://192.168.100.5:31281` or `https://server.aiepic.app`, both with the bearer token. See `docs/guides/integration.md`. The 1 Dec Triton 500 is cleared: the missing `triton_poi_fused_4.cubin` was recompiled under `~/.cache/brief/triton/WI5UBNWX…`, and a one-page PDF returned HTTP 200 (`model` `glm-ocr`). pizote.extract can retry `1589b043-87df-4e92-8665-d1a53f8e3f21.pdf` and `e4f2e713-8358-4a06-af40-c6637627beef.pdf`. A known good sample that reads `FERRY 1200` is still unrun. The page used for the retest had no real text, and GLM-OCR invented a description.
4. The sleep hook on disk is `ethtool wol g`. BIOS Wake-on-LAN on and ErP off are still unconfirmed.
5. Callers on the LAN use `https://192.168.100.5:31281`. Callers on the internet use `https://server.aiepic.app`. Both need the bearer token. Do not edit Pilo News. Do not copy the Herald Fox key or the API token into this file.

## This session

6 Dec 2026, checked 16:22 (UTC-6). `brief-api` is active, started 16:16:36. Strata is active, started 16:18:41. `GET /healthz` was `idle` at 16:21 and `completed` on the close re-check. `python3 -m brief self-test` passed. Pilo News was not edited.

- Each pass lists the desks and takes one eligible article from each before a second from any desk. The next pass continues the circle.
- A pass takes one stored-text article from each desk that has one. A page that is still missing or paced is not queued. A refusal or a week-long rate limit stays until **Retry this**.
- Digital-technology had no stored text inside the 3-day window. The 16:18 pass included it. One paced story moved from failed to pending and is still waiting on the host.

## Repo status

This directory is a git repository. The public remote is `https://github.com/PiloTracer/pilo.local.ai.git`. Branch `main` tracks `origin/main`. `secret/` is gitignored. The API token and the Herald Fox key are not in this file.

Files in the tree, excluding `brief/__pycache__/`:

- `.cursorrules`
- `.gitignore`
- `CONTEXT.md`
- `README.md`
- `install-wol.sh`
- `docs/guides/integration.md`
- `docs/info/workflow.md`
- `docs/plans/orchestration.md`
- `brief/__init__.py`, `__main__.py`, `activity.py`, `article.py`, `auth.py`, `checks.py`, `client.py`, `config.py`, `documents.py`, `engines.py`, `extract.py`, `fixture.py`, `idle.py`, `jobs.py`, `queue.py`, `server.py`, `standing.py`, `summarize.py`, `upnp.py`
- `static/index.html`, `static/login.html`

## Refresh this file

```bash
systemctl --user is-active ollama.service brief-api.service brief-idle.service strata-main.service vllm-ocr.service vllm-main.service
ss -ltnp | awk '/8001|8002|8090|8788|11434|31281/'
nvidia-smi --query-gpu=memory.used,memory.free --format=csv,noheader
curl -fsS --max-time 3 http://127.0.0.1:8788/healthz
python3 -m brief status
```

Write the new unit states, ports, model ids, and whatever **Next work** item just finished. Leave the token out.
