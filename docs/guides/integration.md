# Call Article brief

Two ways to reach the same API. Both require the bearer token. The token is not the password for the page at `http://127.0.0.1:8788`.

| From | Base URL | TLS |
| --- | --- | --- |
| This LAN | `https://192.168.100.5:31281` | The certificate in the client bundle. It names `brief` and `127.0.0.1`. |
| The internet | `https://server.aiepic.app` | Cloudflare. Use the system trust store. Do not send the home certificate as the only CA. |

`cloudflared.service` on this computer publishes the internet name. If this computer is asleep, that name stops answering until the computer wakes. A magic packet still has to come from inside `192.168.100.0/24`.

## Token

On this computer the token is the `TOKEN=` line in `~/.config/brief/config.env`.

To hand a copy to another machine:

```bash
python3 -m brief export-client
```

That writes `~/.config/brief/remote-bundle/` with `client.py`, `cert.pem`, and `brief.env`. `brief.env` contains `BRIEF_TOKEN`. Copy the folder. Do not put the token in a browser.

For the LAN, leave `brief.env` as exported (`BRIEF_URL` with port `31281`, `BRIEF_CA=./cert.pem`).

For the internet, point the URL at Cloudflare and do not force the home certificate:

```bash
BRIEF_URL=https://server.aiepic.app
BRIEF_TOKEN=<the token>
# leave BRIEF_CA unset
```

`python3 -m brief rotate-token` replaces the token. Export the folder again and update every caller.

## See that it is awake

No token.

```bash
curl -fsS https://server.aiepic.app/healthz
curl -kfsS https://192.168.100.5:31281/healthz
```

`-k` is only for the LAN address, because the certificate does not list `192.168.100.5`. `client.py` trusts `cert.pem` and skips that name check.

A live reply looks like:

```json
{"ok": true, "state": "working", "sleep_ok": false}
```

`state` is `preparing`, `working`, `completed`, or `idle`.

## Extract a document

`POST /v1/documents`

| Field | Required | Meaning |
| --- | --- | --- |
| `filename` | yes | Real suffix, such as `report.pdf` or `scan.tiff` |
| `file` | yes | Base64 of the file bytes |
| `mode` | yes | `stir`, `force`, or `slow` |
| `task` | no | `text` (default), `table`, or `figure`, for pictures that are read with OCR |
| `summarize` | no | `true` runs a Qwen summary after the text is ready |
| `title`, `language` | no | Used only when `summarize` is true. `language` is `en` or `es` |

Word, OpenDocument, HTML, and plain text are read on the CPU. `.doc`, `.ppt`, `.pptx`, `.xls`, `.xlsx`, and `.rtf` are converted, then read. A PDF keeps its own words and inserts the text of each picture in reading order. Raster images that Pillow opens (PNG, JPEG, GIF, WEBP, TIFF, BMP, PPM, AVIF, JPEG 2000, and the rest of that list) are drawn as PNG and read with GLM-OCR. At most 8 pictures. There is no file-size cap. A document call may run for 2 hours. HEIC, video, and a password-protected file are refused.

### Wait for the article already running

`mode` `stir`. The summary on the GPU is allowed to finish. The queue does not start another article. Extraction starts after that. The whole call, including that wait, may take 2 hours. If it is still not finished then, the call returns HTTP 429.

```bash
python3 client.py --document report.pdf --mode stir
```

```bash
B64=$(base64 -w 0 report.pdf)
curl -fsS https://server.aiepic.app/v1/documents \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"filename\":\"report.pdf\",\"mode\":\"stir\",\"file\":\"$B64\"}"
```

The same body against the LAN:

```bash
curl -kfsS \
  https://192.168.100.5:31281/v1/documents \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"filename\":\"report.pdf\",\"mode\":\"stir\",\"file\":\"$B64\"}"
```

### Wait until the process is idle

`mode` `slow`. The queue keeps summarizing. Extraction starts only after the work state is `idle`: nothing is in progress, and the settle window after the last article has passed. The call may take 2 hours. If the process is still busy then, the call returns HTTP 429.

```bash
python3 client.py --document report.pdf --mode slow
```

### Take the GPU now

`mode` `force`. The summary in progress is cut off and is not saved. That article stays eligible and the queue runs it again after the document reply. Use this when the document should not wait.

```bash
python3 client.py --document scan.tiff --mode force
```

## What comes back

```json
{
  "text": "The harbor ferry carried 1200 people.\n\nFIGURE TEXT\n\nThe evening sailing leaves at 18:00.",
  "kind": "pdf",
  "pages": 1,
  "ocr": ["page 1"],
  "truncated": false,
  "model": "glm-ocr",
  "elapsed_ms": 42000
}
```

`text` is the document in reading order. On a PDF, and in an ODT file, words from a picture are placed where the picture sits. In a Word file, picture text is appended after the body. `ocr` lists the pictures that were read. `model` is `glm-ocr` when a picture was read, and `null` when the file was text only. `truncated` means more than 8 pictures were present. Their surrounding text is still in `text`.

Qwen and GLM-OCR do not fit on the GPU together. A text file does not unload Qwen. A picture stops Qwen, reads the picture, and the queue loads Qwen again for the next article.

## Also summarize

`"summarize": true` writes an English and a Spanish summary after the text is ready. That step loads Qwen, so a call that both reads pictures and summarizes switches models twice, under the same `mode`.

```bash
python3 client.py --document report.pdf --mode stir --summarize
```

The reply adds `summaries`, `summary_status`, and `summary_model`.

## Errors

| HTTP | Meaning |
| --- | --- |
| 401 | Missing or wrong token |
| 400 | `mode` is not `stir`, `force`, or `slow`, the file is empty, or it is not a document or image this computer can open |
| 409 | Stop was pressed while the document was running. Nothing was saved |
| 429 | `stir` or `slow` waited 2 hours and the process was still busy |
| 503 | The model server did not answer |

A call with no token is rejected on both addresses. Send a normal `User-Agent`. Cloudflare answers `error code: 1010` when the agent is the bare Python default. `client.py` sends `brief-client`.
