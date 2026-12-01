# Plan: endpoint orchestration

Workflow this plan implements: `docs/info/workflow.md`. Written 30 Nov 2026. The production queue is the Herald Fox partner article API (`GET/PATCH /v1/partner/articles` on `https://heraldfox.com`), not a separate `/v1/jobs` route. Pilo News was not edited. Do not commit unless asked.

## Outcome

While `brief-api` is up and the work state is `idle`, this computer polls every configured endpoint, starts only the vLLM unit that task needs, posts the result back, and arms sleep after three polls that found nothing. `brief-idle` suspends only when that arm is set and the existing desk, GPU, boot, wake, and stay-awake gates pass. After a real wake, polling resumes and no model is loaded until a job asks for one.

Inbound `/v1/articles`, `/v1/summarize`, `/v1/chat/completions`, and `/v1/ocr` go through the same model switch and the same job lock.

## What is true in the code today

- `brief/server.py` calls port 8002 or 8001 and never starts `vllm-main.service` or `vllm-ocr.service`. Both units are installed, disabled, and inactive. Ollama is the process listening on `127.0.0.1:11434`.
- `config.env` still has `MODEL=qwen3.5:9b` and `OCR_MODEL=glm-ocr:q8_0`. `ensure()` will not replace a key that is already set. The vLLM served names are `qwen3.5-9b` and `glm-ocr`. A call with the Ollama tag fails against vLLM.
- `python3 -m brief setup` and `start` rewrite the user units and enable Ollama. That puts Ollama back in front of vLLM.
- `summarize.restart_ollama()` restarts `ollama.service` on a GPU error. `read_page` does not stop the OCR server. After a successful OCR request, `server.py` starts `warm()`, which calls the summary model.
- Work state lives in memory inside whichever process called `activity.py`. `brief-api` and `brief-idle` are different processes, and both write `~/.config/brief/state.json`. The sleeper's copy of the job counter stays at zero during an API request. The `busy` file is written and never read back.
- `idle._after_resume()` restarts `vllm-main` whenever port 8002 is down. That loads Qwen on every wake, including a wake with no work or with only an OCR job.
- Nothing polls an external queue. Remote work arrives only if a caller can connect inbound and, when the machine is asleep, send a magic packet first.
- The public inbound path is still closed. The Telecable router does not answer UPnP, and a connect to the public address on port `31281` timed out. Outbound polls do not need that forward. Wake during sleep still does, unless someone wakes the computer locally.

## Design

One new module, `brief/engines.py`, owns systemd for Ollama and the two vLLM units. Callers pass `main` or `ocr`. The function stops Ollama, stops the other unit, starts the requested unit, and blocks until `/models` returns 200 or 180 seconds pass. `stop_all()` stops both units and Ollama. Startup of `brief-api` calls `stop_all()` so a leftover GPU process from a crash is not still resident.

One new module, `brief/queue.py`, owns endpoints, the outbox, and the empty count. `~/.config/brief/endpoints.json` is mode 0600 and is never written into the repo, `CONTEXT.md`, or the remote client bundle. The outbox is `~/.config/brief/outbox/<endpoint>/<job id>.json`.

The poll loop is a daemon thread started by `serve()`, in the API process, so the job lock and `activity.begin_job` stay in one memory. The thread waits until `activity.view()` reports `idle` and the server job lock is free. It then flushes the outbox, fetches job lists, and either runs one batch or increments the empty count. Sleep arm, empty count, and model readiness are fields in the status file the API already publishes.

`brief/idle.py` stops deciding the work phase. It reads `state.json`. It suspends when `sleep_armed` is true and `blockers()` is empty. `blockers()` keeps the desk, GPU, stay-awake, boot, and wake checks, and it treats `preparing`, `working`, and `completed` from that file as blockers. It does not call `activity.view()` and does not restart `vllm-main` after wake. A successful suspend still writes `resumed-at`. The poll thread sees a new mtime on that file, sets the empty count to 0, clears `sleep_armed`, and polls at once.

`_write_units()`, `setup`, `start`, `stop`, and `status` manage `brief-api`, `brief-idle`, `vllm-main`, and `vllm-ocr`. They do not enable or start Ollama. `stop` stops the API, the sleeper, and both vLLM units. Model units stay disabled. The API starts them for a job and stops them again.

Chat, article, and the older summarize route are `main`. OCR is `ocr`. Handlers call `engines.ensure` inside the job lock before the model call. The post-OCR `warm()` thread is removed so a scan does not load Qwen.

Batch rule inside the poll thread: group the fetched jobs by task, cap at `batch_limit` (default 8), prefer the task whose unit is already answering `/models`, otherwise run `summarize` before `ocr`. Jobs left over stay on the endpoint until a later poll. Do not fetch a new list while a batch is running.

Empty rule: a pass increments the count only when the outbox is empty and every endpoint returned a list with no jobs, or failed. At `empty_polls` (default 3) set `sleep_armed`, call `stop_all()`, and let the sleeper wait for the desk. Any claimed job, any inbound completion, and any wake clear the count and the arm. An unsent outbox item also clears the arm and blocks the increment.

Result delivery uses the contract in the workflow doc. The poll thread writes the outbox before the post, so a crash after a successful model call can at worst run the job again. Endpoints must treat a second success post for the same id as the same completion. Checker failure retries once inside `build_article`, then posts `ok: false`. A unit that misses the 180 second budget posts `ok: false` for that batch and does not call the model.

Default poll period is 60 seconds. The thread sleeps in short steps so a wake or a new `idle` is noticed within a few seconds. It does not issue HTTP fetches unless the state is `idle`.

## Phases

Work the phases in order. Each phase is shippable on its own. Do not begin a phase by switching the live model under an API that still expects Ollama.

### 1. Engine switch

Add `brief/engines.py` with `ensure(settings, kind)`, `stop_all()`, and `ready(settings, kind)`. Kind is `main` or `ocr`.

- `ensure("main")` stops `ollama.service` and `vllm-ocr.service`, starts `vllm-main.service`, polls `VLLM_URL + "/models"`.
- `ensure("ocr")` stops `ollama.service` and `vllm-main.service`, starts `vllm-ocr.service`, polls `OCR_URL + "/models"`.
- Use `activity.begin_prepare` / `end_prepare` around the wait so the sleeper sees `preparing`.
- On a GPU-style failure inside `summarize`, restart the unit that `ensure` last started. Delete the Ollama restart from that path.
- In `server.py`, call `ensure` inside `_job` for chat, article, summarize, and OCR. Remove the thread that calls `warm()` after OCR.
- Point code defaults and a deliberate config update at `MODEL=qwen3.5-9b` and `OCR_MODEL=glm-ocr`. Restart `brief-api` after the file change. Leave the token untouched.
- Change `_write_units()` so `brief-api.service` does not `After=` or `Want=` `ollama.service`. `setup` and `start` must not enable Ollama. `status` prints the four units and which ports answer.

Prove it with one English article through `POST /v1/articles` and one OCR image whose text is `FERRY 1200`, with the other unit stopped before each call. Confirm `nvidia-smi` never shows both model processes. Then stop both units.

### 2. One work state

- `activity.write_status` remains the API's write of `state.json`. Add `sleep_armed`, `empty_polls`, `empty_target`, and `models` to that body.
- `idle.report` reads the file for the phase. It still computes desk and GPU blockers itself, still sets `sleep_ok`, and writes those blocker fields back without changing `state` to a value the idle process invented. If the file is missing or older than two minutes, treat the work state as unknown and do not suspend.
- `idle.loop` suspends only when `sleep_armed` is true and `sleep_ok` is true. Until phase 3 exists, nothing sets `sleep_armed`, so this phase will not suspend on its own. Say that in the log line.
- Remove the `vllm-main` restart and the summary warmup from `_after_resume`. Keep `resumed-at` and the UPnP remap.
- Read the `busy` file as a `working` blocker if the API's status file has not flipped yet.

Prove it by starting a long local summarize and watching `state.json` stay `working` for the whole call while `brief-idle` is active. `sleep_ok` stays false. After the call, the file returns to `completed` and then `idle`.

### 3. Queue, outbox, and poll thread

Add `brief/queue.py` and the poll thread in `server.serve`.

- Load `endpoints.json`. Refuse world-readable modes by tightening to 0600 on load. Missing file means zero endpoints.
- HTTP client: `GET {base}/v1/jobs` and `POST {base}/v1/jobs/{id}/result`, bearer token, timeouts around 20 seconds, no redirects to private addresses. Reuse the SSRF guard for any article `url` inside a job. Accept the image only under the existing 8 MB cap.
- Outbox write is atomic (temp file, then replace). Flush outbox items for an endpoint before reading its job list. A 2xx deletes the file. A failure leaves it.
- Apply the batch rule and call `engines.ensure` once per batch, then the existing `build_article` or `read_page` per job, inside `_job`.
- Maintain the empty count and `sleep_armed` as specified in the design section. Call `stop_all()` when the count reaches 3.
- Watch `resumed-at`. On a newer timestamp than the last poll, reset the count, clear the arm, and fetch immediately.
- On API startup, `stop_all()` then start the thread. The thread must not run a model during the first seconds of a boot if the sleeper's boot gate is irrelevant to polling: polling is allowed; suspend is not, and that remains the sleeper's job.

Add a fixture server under `brief/fixture.py`, bound to `127.0.0.1` and an ephemeral port, that serves the contract. Drive it from `python3 -m brief self-test` with `engines.ensure` and the model calls stubbed. Cases: empty list increments; third empty arms sleep; a summarize job selects `main` and posts the article body; an OCR job selects `ocr`; a mixed list runs one task and leaves the other; a 503 on the result post keeps the outbox and does not increment; a down endpoint plus a good endpoint still runs the good job; a wake timestamp resets the count; `working` skips the fetch.

### 4. Sleeper uses the arm

After phase 3 can set `sleep_armed`, allow `idle.loop` to suspend again.

- Before `systemctl suspend -i`, require both units inactive. If the API has not stopped them, the sleeper stops them and waits until the ports are closed.
- Keep the "clock jumped at least 8 seconds" test so an aborted suspend is not treated as a wake that just succeeded. On abort, log it, refresh `resumed-at`, and do not clear a true arm by pretending work arrived. The poll thread's reaction to `resumed-at` would reset the count; an aborted suspend must not look like a wake. Write a different marker, or have the sleeper set `resumed-at` only when the clock jump says sleep happened. Today it writes `resumed-at` on failure too. Change that: write it only after a real sleep, at the start of the resume path.
- Do not suspend when `state.json` is stale.

Prove it with the fixture returning no jobs, the desk idle monitor overridden in a unit test (pass a clock and a fake idle function, do not suspend the real machine in the test). One manual run, with LogicBison away from the keyboard and the fixture empty, may suspend the real computer. Do that only on purpose, and only after the sleep hook is magic-packet-only. The hook on disk already runs `ethtool wol g`. The live `Wake-on` flag still needs a root check, and no successful suspend-and-wake has been recorded since the unicast abort at 09:06.

### 5. Operator surface

- `python3 -m brief status` prints each endpoint name and base URL, the last poll time, the last error, the empty count, whether sleep is armed, and which model unit is up. Never print tokens.
- `python3 -m brief endpoints` adds or removes a name, URL, and token in `endpoints.json`.
- `doctor` checks unit files no longer enable Ollama, both launch scripts exist, and `endpoints.json` is mode 0600.
- README: replace the "callers wake, then POST" story for remote queues with this poll loop. Keep the inbound API and the magic-packet wake note. State that Pilo News is unchanged until its queue exists and LogicBison asks for that edit.

## Tests that must exist before calling it done

| Check | How |
| --- | --- |
| Unit switch stops the other server and Ollama | Phase 1, live GPU, one article and one `FERRY 1200` scan |
| Status file stays `working` across both processes | Phase 2, live, idle service running |
| Three empty polls arm sleep and do not suspend while the desk is busy | Phase 3 and 4, fixture plus a fake idle clock |
| Mixed queue does not load both models | Fixture with stubbed `ensure`, assert the call order |
| Result 503 is retried from the outbox without a second model call | Fixture |
| Wake resets the empty count and does not start vLLM | Fixture, touch `resumed-at` |
| `setup` unit text does not enable Ollama | Read the writer output in `self-test` |
| Real suspend | Separate, manual, after a root Wake-on-LAN check |

`self-test` must not download weights or bind the public port.

## Out of scope

- Editing `/media/admin/Data/Projects/pilo-news`, including its DeepSeek defaults.
- A router forward of TCP `31281` and UDP 9, and any claim that the API is reachable from the internet.
- BIOS Wake-on-LAN and ErP. Those still have to be confirmed on the machine, outside this repo.
- Running both models, or serving `QuantTrio/Qwen3.5-9B-AWQ`.
- A second always-on computer or a tunnel. The tunnel would die during sleep.
- Replacing the local HTTP API with the poll loop. Direct calls stay.

## Session note

When a phase changes units, ports, model ids, or `config.env`, update `CONTEXT.md` **Live snapshot** and **Next work** before the session ends. Leave the token and the endpoint tokens out of that file.
