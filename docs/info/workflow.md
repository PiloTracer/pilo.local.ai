# Work orchestration

Last aligned with the code on 30 Nov 2026. The poll loop, model switch, and sleeper described here are what `brief/` does.

Article brief pulls work from pre-configured Herald Fox partner endpoints, runs one model at a time, writes the result back, and suspends only when nothing is runnable and the desk is idle. The card is an RTX 4070 SUPER with 12 GB. Qwen and GLM-OCR do not fit together.

## Decisions that close the gaps

The eight requirements are the product rules. These decisions make them safe on this computer.

1. **Pull while awake.** Each poll asks every configured endpoint for partner articles. `processing=parsed` or `new` is a summary (Qwen). `processing=summarized` is a download of the missing page text and does not load a model. OCR is a local `POST /v1/ocr` and starts GLM-OCR. The endpoint does not choose a model. This computer does.
2. **One status, one job.** Work state is `preparing`, `working`, `completed`, or `idle`. A model starts only in `idle`. One job runs at a time. `completed` lasts 45 seconds so the result can leave and a follow-up can start before sleep.
3. **One model.** Summaries, article briefs, and chat use `vllm-main` (`qwen3.5-9b` on port 8002). OCR uses `vllm-ocr` (`glm-ocr` on port 8001). Starting a model stops Ollama and stops the other vLLM unit first. Both units stay stopped when there is nothing to run.
4. **One article per desk, then the next desk.** Each pass reads `GET /v1/desks` and takes the oldest eligible article from each desk before any desk contributes a second. The circle continues on the next pass. A desk with stored text (`parsed`, or `new` with `source_text_status=ok`) is summarized, and the headline is rewritten with that summary. A desk with nothing stored asks Herald Fox for one missing page (`defer=true`). If that desk's fresh articles already failed on a short pace or a give-up, one of those is asked again (`refresh=true`). A pending request is left for Herald Fox. A login wall, paywall, robots refusal, proprietary source, or a rate limit of a week or longer stays failed until **Retry this**. At most 4 page requests are posted in one pass. A summarized article is given text only when Herald Fox already holds it.
5. **Complete means the partner API stored the write.** The model finishing is not enough. The PATCH body is stored in a local outbox until that endpoint returns success. A checker failure is not written back. The failed summary is tried three more times, and a failed title is tried three more times without writing the summary again. Neither retry reads Herald Fox. If it still fails, the article is tried again after 2 minutes while it is still inside `ARTICLE_MAX_AGE_DAYS` (3 by default). A download failure still waits an hour after the third miss. An article older than that window is not parsed and is not summarized.
6. **Three empty polls arm sleep. They do not suspend by themselves.** An empty poll is one pass over every endpoint that claims nothing. The pass still counts as empty when an endpoint times out or returns an error; that failure is logged and does not look like queued work. After 3 empty polls in a row (`EMPTY_POLLS=3`, `POLL_SECONDS=60`), sleep is armed. The computer suspends on the next sleeper tick that is also desk-idle, GPU-idle, past the boot and wake waits, and not in stay-awake. Suspending while someone is typing would drop the desktop out from under them. The desk rule stays.
7. **Sleep cannot poll.** A job that arrives while the computer is suspended waits until a magic packet on the Ethernet port wakes it, or until someone wakes it locally. On wake the app polls immediately, resets the empty count, and does not load a model until a job asks for one.
8. **Inbound calls use the same switch.** The local page and `POST /v1/articles`, `/v1/ocr`, `/v1/summarize`, and `/v1/chat/completions` start the same model the task needs. They take the one job lock, so a poll will not claim remote work during that call. A finished inbound call resets the empty count.

Pilo News was not edited. Its public site already serves `GET` and `PATCH /v1/partner/articles` on `https://heraldfox.com` (a call without `X-API-Key` returns 401). Summaries written there become visible on the public channel pages, so this computer does not call production until an endpoint is saved with `python3 -m brief endpoints add`. No key is stored in the repo.

## Actors

| Actor | Role |
| --- | --- |
| Endpoint | Website or server that lists pending jobs and accepts a result. Many may be configured. Tokens stay in `~/.config/brief/endpoints.json`. |
| Orchestrator | Poll loop inside the API process. Claims work only while `idle`, starts one vLLM unit, runs the job, posts the result. |
| Model units | `vllm-main.service` and `vllm-ocr.service`. Disabled until a job needs them. Ollama is stopped before either start and is not enabled again by setup. |
| Sleeper | `brief-idle.service`. Reads the orchestrator's verdict. Suspends with `systemctl suspend -i` only when sleep is armed and the desk gates pass. |
| Wake | UDP port 9 magic packet to Ethernet MAC `d8:5e:d3:6f:6e:50`. The Wi-Fi MAC is not the wake target. |

## State

| State | Meaning | Poll? | Start a model? | Suspend? |
| --- | --- | --- | --- | --- |
| `preparing` | A vLLM unit is starting, or a warmup is running | no | already starting | no |
| `working` | A job holds the lock | no | no | no |
| `completed` | The job finished. Settle window still open (45 s) | no | no | no |
| `idle` | Nothing in flight, settle elapsed, no unit is loading | yes | yes, if a job was claimed | only if sleep is armed and the desk gates pass |

`GET /healthz` stays `{"ok": true, "state", "sleep_ok"}`. `sleep_ok` is true only when the table allows suspend. A green health check still does not mean a model is loaded.

The API process is the only writer of that work state. The sleeper reads `~/.config/brief/state.json` plus the desk and GPU checks. It does not invent a second work state in its own memory.

## Workflow

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Poll: process is up
    Poll --> Idle: jobs claimed, wait until idle
    Poll --> Prepare: idle and a job was claimed
    Poll --> Arm: nothing claimable
    Arm --> Arm: empty count is 1 or 2
    Arm --> SleepWait: empty count is 3
    SleepWait --> Suspend: desk gates pass
    SleepWait --> Poll: a later poll finds work, or the desk is in use
    Prepare --> Work: the unit answers /models
    Prepare --> ReportFail: the unit does not become ready
    Work --> Report: model returned
    Work --> ReportFail: model or checker failed
    Report --> Idle: endpoint accepted the result
    ReportFail --> Idle: endpoint accepted the error
    Suspend --> Wake
    Wake --> Poll: reset empty count, load no model yet
```

One awake cycle:

1. The orchestrator is running and the state is `idle`. Both vLLM units are stopped unless a previous job in this cycle is still the one we are batching.
2. It requests the job list from each endpoint. A list that is not JSON, or an HTTP error, is a failed endpoint for this pass. Jobs already in the outbox are posted again before any new job is considered.
3. If the pass returns no jobs, add 1 to the empty count. At 3, arm sleep, stop both vLLM units, and leave the sleeper to apply the desk gates. Reset the count to 0 when any later pass returns a job, when an inbound call finishes, or when the computer wakes.
4. If the pass returns jobs, reset the empty count and disarm sleep. Group them by `task`. Keep at most 8 of the task that should run now. Leave the rest on the endpoint by not taking them. Taking a job means this process will run it; the endpoint keeps the job until it accepts a result.
5. Confirm the state is still `idle` and the job lock is free. If an inbound call took the lock, put nothing in progress and poll again later.
6. Stop Ollama if it is active. Stop the vLLM unit this task does not use. Start the unit it does use. State becomes `preparing` until `GET /v1/models` on that unit returns 200, or until the start budget (180 seconds) expires.
7. For each job in the batch, take the job lock, set `working`, run the existing summary or OCR path, and write the result to the outbox.
8. Post each outbox item to the endpoint that owned the job. On success, delete the outbox item. State becomes `completed`, then `idle` after 45 seconds.
9. Poll again. If the next pass still has work for the model that is up, keep it. If the next pass needs the other model, stop this one and go back to step 6. If the next pass is empty, stop the model after the batch and continue the empty count.

Summarize jobs use the article path: English and Spanish, continuous prose, at least 80 characters, facts from the source only, `check_summary`, then three more tries of that summary if it fails. The headline is rewritten after the summary passes. `check_title` requires different wording and facts from the original headline or the article. A failed title is tried three more times without generating the summary again. Neither retry reads Herald Fox. Sentence count and extra length do not fail the draft. The prompt tells the model to write fewer than 450 characters. The checker does not measure that limit, so a longer draft still passes. The checker rejects an unfinished sentence, an em dash, an en dash, a stock word, an "It's not X. It's Y." pair, a number that is not in the article, and two sentences under eight words in a row. Herald Fox downloads a publisher page only for an article whose source text is missing, and only when this computer posts `source-text` once. A decimal and an abbreviation period (`55.5`, `U.S.`) are rewritten before the checker sees them. The retry says the failed rule in words. A voice pass then rewrites a passing draft. It replaces the draft only if it still passes `check_summary` and keeps the draft. **Stop** on the local page aborts the summary in progress, unloads the model, and leaves that article eligible for the next run. OCR jobs use `read_page` with task `text`, `table`, or `figure`. Image cap 8 MB.

## Endpoint contract

The live contract is the Herald Fox partner article API. Header `X-API-Key` on every call. The base URL in production is `https://heraldfox.com`. Tokens stay in `endpoints.json`.

| `processing` | What is stored | What this computer does |
| --- | --- | --- |
| `parsed` | content, no summary | Read the stored text, summarize in the article's language, `PATCH` the summary |
| `new`, `source_text_status=ok` | feed or page text already stored | `GET` the article, summarize that text, `PATCH` content and summary. No new download |
| `new`, source text missing | neither | `POST .../source-text` once. The server tries one download immediately. `200` with text is summarized. `202` waits and is not shown as a failure. The client does not post again while it is pending |
| `new`, `pending`, `blocked`, `skipped` | a request already exists | Do not post again. Pending is summarized when it becomes `ok`. Blocked and skipped stay until **Retry this** |
| `new`, `failed` | the page was not stored | A short pace or a give-up is asked again on that desk's turn, one article, with `refresh=true`. A refusal or a rate limit of a week or longer stays until **Retry this** |
| `summarized` | summary, no content | `PATCH` content only when source text is already `ok`. No new download |
| `ready` | both | Skip |

Lists are filtered to `status=published`. The summary is one language, continuous prose of at least 80 characters, checked by `check_summary`, with one retry that names the failed rule, then a voice pass that replaces the draft when it still passes the same check. A rewrite under 450 characters replaces a longer draft. The headline is rewritten in the article's language. The new title must differ from the original and may use only facts in that headline or the article. The PATCH sends `title` with `summary`, `summary_language`, and `expected_revision`. A title that fails the check is not saved. That title is tried three more times before the failure is recorded, and those tries do not generate the summary again or call Herald Fox. A 409 re-reads the article and retries the same body once. A 503 leaves the body in the outbox and does not run the model again. A checker failure waits 2 minutes and is tried again while the article is inside `ARTICLE_MAX_AGE_DAYS`. A source-text refusal is not requested again until **Retry this**. A short pace that was stored as failed is asked again when that desk has no stored text. An article older than that window is skipped. On each desk, stored text is taken ahead of a download. Desks take turns, one article each. `python3 -m brief config ARTICLE_MAX_AGE_DAYS 3` changes the window.

OCR is not a partner state. `POST /v1/ocr` with `{"image": "<base64>", "task": "text"}` stops Qwen, starts GLM-OCR, and returns the text. `task` may be `text`, `table`, or `figure`.

```bash
python3 -m brief endpoints add --name herald --url https://heraldfox.com --token "$KEY"
python3 -m brief endpoints list
python3 -m brief endpoints remove --name herald
```

Optional `--industry` and `--language` (`en` or `es`) narrow the list. Writing a summary publishes it on the channel page. Add the key only when that is what you want.

## Sleep and wake

Sleep is armed only after 3 consecutive empty polls. The sleeper then requires all of the following, which already exist:

- Work state `idle`
- No stay-awake file younger than 6 hours
- Up at least 10 minutes since boot
- At least 3 minutes since the last wake
- Keyboard and mouse idle for `IDLE_MINUTES` (15), or no active desktop session when the idle monitor is missing
- GPU utilization under 50%
- Both vLLM units stopped

Before the suspend call, the orchestrator stops both model units. `systemctl suspend -i` is required because the desktop session holds a sleep inhibitor.

On a resume that actually slept (boot clock jumped by at least 8 seconds):

1. Write `resumed-at`.
2. Reset the empty count and disarm sleep.
3. Poll as soon as the process is up.
4. Do not start `vllm-main` or `vllm-ocr` until step 6 of the workflow has a job.

If suspend returns immediately, the machine did not sleep. Leave it awake, keep the empty count, and try again on a later tick. A magic-packet-only wake setting is what allows suspend to stick. Unicast wake aborts suspend on this Ethernet card.

While the computer is asleep the orchestrator is not running. An endpoint that enqueues a job and needs it soon sends a magic packet to the Ethernet MAC, then waits until `GET /healthz` on this computer succeeds, the same way the remote client already waits. The packet does not contain the job. The job moves only over the poll.

## Configuration

`~/.config/brief/config.env` keeps the model ids and URLs: `MODEL=qwen3.5-9b` and `OCR_MODEL=glm-ocr`.

`~/.config/brief/endpoints.json` (mode 0600), absent from the repo:

```json
{
  "poll_seconds": 60,
  "empty_polls": 3,
  "batch_limit": 8,
  "endpoints": [
    {"name": "pilo", "base_url": "https://news.example/brief", "token": "endpoint-token"}
  ]
}
```

An empty `endpoints` list is valid. The loop then polls nothing, counts every pass as empty, and can suspend under the desk gates. Inbound calls still work.

## Sample scenarios

Times below use the defaults: a poll every 60 seconds, sleep armed at 3 empty polls, a 45 second settle, and 15 minutes away from the keyboard. Model load is the slow part and varies; the scenarios treat a ready unit as "the server answered `/models`".

### 1. One summary, then the desk is empty

The computer is awake, state `idle`, both models stopped. One endpoint lists `art_1842`, task `summarize`. The other endpoints list nothing.

The empty count goes to 0. Ollama is stopped. `vllm-ocr` stays stopped. `vllm-main` starts and the state is `preparing`. When port 8002 answers, the state is `working`. The article path writes English and Spanish summaries. The outbox post returns 204. The state is `completed` for 45 seconds, then `idle`. `vllm-main` is still up.

The next three polls, a minute apart, list no jobs. After the third, sleep is armed and `vllm-main` is stopped. The keyboard has been idle for 20 minutes and the GPU is under 50%, so the sleeper suspends.

### 2. One OCR job

State is `idle`. The only job is `scan_77`, task `ocr`, image of a sign that reads `FERRY 1200`.

`vllm-main` is stopped if it was up. `vllm-ocr` starts. `read_page` returns the sign text. The result post is `{"ok": true, "text": "FERRY 1200", "model": "glm-ocr"}`. After settle, the next empty polls follow scenario 1. Qwen is never loaded in this cycle.

### 3. Both tasks in one poll

The list contains three summaries and two OCR jobs. Nothing is loaded, so the summaries run first, at most 8, which is all three. One Qwen load serves `art_1`, `art_2`, and `art_3`. Each result is posted before the next job starts. The two OCR jobs stay listed because this batch did not take them.

After the last summary settles to `idle`, the next poll still shows the two scans. Qwen is stopped. GLM-OCR starts. Both scans run on that one load. The following poll is empty and the empty count starts at 1.

### 4. OCR is already loaded and a summary arrives with more scans

GLM-OCR is up because the previous batch was OCR and the next poll has not stopped it yet. This poll lists one summary and one scan. The scan runs on the loaded model. The summary waits on the endpoint. The poll after that scan sees only the summary, stops GLM, starts Qwen, and runs it.

### 5. Someone is at the desk and the queue is empty

Three polls return no jobs. Sleep is armed and the models are stopped. The idle monitor says the keyboard was used 4 seconds ago, so `sleep_ok` is false. The computer stays up. The orchestrator keeps polling every minute. A job in a later poll disarms sleep and runs. If no job appears, suspend happens only after the keyboard has been idle for 15 minutes and the other desk gates pass.

### 6. Someone is at the desk and a summary is waiting

State is `idle`. The poll finds one summary. It runs even though the desk is in use. Sleep stays disarmed. The desktop and the model share the GPU; the job lock still admits only one job. The sleeper will not suspend during `preparing`, `working`, or `completed`.

### 7. One endpoint is down, another has a scan

The Pilo endpoint times out. A second endpoint returns one OCR job. The timeout is logged. The empty count is reset because a job was claimed. GLM-OCR runs that scan and the result is posted to the second endpoint. Pilo is tried again on the next poll. A down endpoint never counts as a pending job, and it does not block the other endpoints.

### 8. Every endpoint fails three times

Both endpoints time out on three passes in a row. Each pass is empty. Sleep arms. If the desk gates pass, the computer suspends. Jobs that were not fetched are still on the endpoints. They run after the next wake, when a poll succeeds.

### 9. Asleep when a job is queued

The computer is suspended. An endpoint stores `art_1900` and sends a magic packet to `d8:5e:d3:6f:6e:50`. The machine resumes. `resumed-at` is written. The empty count is 0 and no model starts. The orchestrator polls, claims `art_1900`, and only then starts Qwen. The endpoint's wake helper may also watch `GET /healthz` and wait for the result post. The three-minute post-wake gate blocks suspend until that window has passed, which covers a slow first poll.

### 10. Wake with nothing queued

Someone presses a key, or a packet arrives with no job behind it. The app polls immediately. Three empty polls arm sleep. Suspend waits out the three-minute wake gate and the desk gate. No model is loaded for those empty polls.

### 11. Suspend does not stick

Sleep is armed and the sleeper runs `systemctl suspend -i`. The kernel aborts the freeze, so the boot clock barely moves. The sleeper logs that suspend did not happen, refreshes `resumed-at`, and does not pretend the machine slept. The empty count stays at 3. Models stay stopped. Another attempt waits for the wake gate. The usual cause on this card is a unicast wake flag re-applied at suspend time.

### 12. The checker rejects a summary

Qwen returns an English summary outside the length rule. `check_summary` fails. The article path retries once. The second text passes and the success result is posted. If the second text also fails, the outbox stores `ok: false` with the checker reason, the endpoint accepts it, and the job leaves the list. The model is not restarted for that failure.

### 13. The result post fails

The summary is good and the outbox has the body. The endpoint returns 503. The job stays in the outbox and on the endpoint list. The state returns to `idle`. The next poll posts the outbox before it claims anything else. It does not run Qwen again for that id. The empty count is not increased while an outbox item is still unsent. Sleep stays disarmed so a stored result is not stranded behind suspend.

### 14. The model does not become ready

The task is `summarize`. Ollama and `vllm-ocr` stop, `vllm-main` starts, and port 8002 is still closed after 180 seconds. No article call is made. The outbox stores an error result for each job in that batch. If the endpoint accepts the errors, those jobs are done. Sleep is not armed by a failure. The next poll can try again with whatever the endpoint lists, including a requeued id.

### 15. Local page while a remote job is running

State is `working` on a remote summary. The browser at `http://127.0.0.1:8788` posts `/v1/articles`. The job lock wait exceeds 300 seconds, or the remote job ends and the inbound call proceeds. If it gets the lock, it uses the model switch too: Qwen is already up, so it does not start GLM. The poll does not claim a new remote job until the state is `idle` again.

### 16. Inbound OCR while Qwen is up

The local page is idle and a client posts `/v1/ocr`. The handler stops `vllm-main`, starts `vllm-ocr`, then calls `read_page`. It does not warm Qwen afterwards. The empty count resets. The next idle poll decides which model, if any, is needed.

### 17. Stay-awake

`python3 -m brief stay-awake` is in effect. Polls, model switches, and result posts behave as above. Three empty polls arm the work side, and the sleeper still refuses because stay-awake is set, for up to 6 hours. `allow-sleep` removes that gate.

### 18. No endpoints configured

`endpoints.json` has an empty list. Every pass is empty. After three passes, sleep can arm. The local page and the HTTPS API still accept direct calls. A direct call resets the empty count and runs the model switch.

### 19. Two polls would overlap

A summary is still in `completed`. The poll timer fires. The orchestrator sees a state other than `idle` and does not request job lists. The empty count does not change. When settle ends, the following poll runs. A second orchestrator process is not started; the API process owns the loop.

### 20. Crash after the model returns and before the post

The process dies with a result only in memory. The endpoint still lists the job. After the API is back and the state is `idle`, the poll runs the job again and posts a new result. The endpoint treats a repeated success post as the same completion. There is no second model on the GPU from the dead process: both units are stopped on API start, then started only for a claimed job.
