"""Talk to the local vLLM servers."""

import http.client
import json
import logging
import subprocess
import time
import urllib.error
import urllib.request

from brief.extract import chunk_text


SYSTEM = (
    "You write faithful article summaries. "
    "Use only facts that appear in the source. "
    "Keep important names, numbers, and dates. "
    "Do not add background, guesses, or advice. "
    "Do not copy long phrases from the source. "
    "Start directly with the summary."
)

LENGTHS = {
    "brief": "Write 4 to 6 short bullet points.",
    "standard": "Write about 150 to 200 words.",
    "detailed": "Write 300 to 400 words, with a short heading for each major point.",
}
FORMATS = {
    "bullets": "Use bullet points.",
    "paragraph": "Use plain paragraphs and no bullet points.",
}
PREDICT = {"brief": 320, "standard": 600, "detailed": 1000}

log = logging.getLogger("brief")


class SummaryError(Exception):
    pass


def _ctx_for(text):
    if len(text) < 4000:
        return 4096
    return 8192


def _gpu_failure(message):
    text = message.lower()
    needles = (
        "cuda",
        "out of memory",
        "nvml",
        "no cuda",
        "gpu driver",
        "failed to load",
        "cubin",
        "tritonbundler",
        "torchinductor",
    )
    return any(needle in text for needle in needles)


def ollama_ready(settings):
    try:
        with urllib.request.urlopen(settings.vllm_url + "/models", timeout=3) as response:
            return response.status == 200
    except Exception:
        return False


class _TrackedConnection(http.client.HTTPConnection):
    """A model connection Stop can close while it is still reading."""

    def connect(self):
        from brief.jobs import watch_socket

        super().connect()
        watch_socket(self.sock)

    def close(self):
        from brief.jobs import unwatch_socket

        unwatch_socket(getattr(self, "sock", None))
        super().close()


class _TrackedHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_TrackedConnection, req)


def _openai_chat(base_url, payload, timeout=240):
    from brief.jobs import Stopped, checkpoint, interrupted, stop_requested

    def _halted():
        return stop_requested() or interrupted()

    checkpoint()
    if _halted():
        raise Stopped()
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(_TrackedHandler)
    try:
        with opener.open(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if _halted():
            raise Stopped() from exc
        detail = exc.read().decode("utf-8", "replace")
        raise SummaryError(detail[:500]) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        if _halted():
            raise Stopped() from exc
        reason = getattr(exc, "reason", None) or exc
        raise SummaryError(f"The model server is not responding: {reason}") from exc


def _message_text(data):
    choices = data.get("choices") or []
    if not choices:
        raise SummaryError("The model returned no choices")
    message = choices[0].get("message") or {}
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    content = str(content).strip()
    if not content:
        raise SummaryError("The model returned an empty summary")
    usage = data.get("usage") or {}
    return content, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


def read_page(settings, image_b64, task="text", timeout=240, _retried=False):
    """Read text from one image with the small OCR model, then free the GPU."""
    prompts = {
        "text": "Text Recognition:",
        "table": "Table Recognition:",
        "figure": "Figure Recognition:",
    }
    if task not in prompts:
        raise SummaryError("task must be text, table, or figure")
    image = image_b64 if str(image_b64).startswith("data:") else "data:image/png;base64," + image_b64
    try:
        data = _openai_chat(
            settings.ocr_url,
            {
                "model": settings.ocr_model,
                "temperature": 0,
                "max_tokens": 2048,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompts[task]},
                            {"type": "image_url", "image_url": {"url": image}},
                        ],
                    }
                ],
            },
            timeout=timeout,
        )
    except SummaryError as exc:
        message = str(exc)
        if not _retried and ("cubin" in message.lower() or "tritonbundler" in message.lower()):
            log.warning("OCR kernel was still compiling, trying once more: %s", exc)
            time.sleep(5)
            return read_page(settings, image_b64, task, timeout, _retried=True)
        if not _retried and _gpu_failure(message):
            log.warning("OCR failed on the GPU, restarting it once: %s", exc)
            from brief import engines

            engines.restart_current(settings)
            return read_page(settings, image_b64, task, timeout, _retried=True)
        raise
    content, _prompt, _completion = _message_text(data)
    return content


def warm(settings):
    """Confirm the summary model answers."""
    from brief import activity

    activity.begin_prepare("warming the summary model")
    try:
        if not ollama_ready(settings):
            return
        started = time.perf_counter()
        try:
            complete(settings, [{"role": "user", "content": "ok"}], temperature=0, num_predict=1)
        except Exception:
            log.exception("model warmup failed")
            return
        log.info("model warm in %.1fs", time.perf_counter() - started)
    finally:
        activity.end_prepare()


def restart_ollama():
    subprocess.run(
        ["systemctl", "--user", "restart", "ollama.service"],
        check=False,
        timeout=40,
    )


def complete(settings, messages, *, temperature=0.2, num_predict=400, num_ctx=4096):
    """One vLLM chat call. Returns content plus token counts."""
    data = _openai_chat(
        settings.vllm_url,
        {
            "model": settings.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": num_predict,
            "chat_template_kwargs": {"enable_thinking": False},
        },
    )
    content, prompt_tokens, completion_tokens = _message_text(data)
    return {
        "content": content,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }


def _chat(settings, user, num_ctx, num_predict, allow_think_retry=True):
    result = complete(
        settings,
        [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": user},
        ],
        temperature=0.2,
        num_predict=num_predict,
        num_ctx=num_ctx,
    )
    return result["content"]


def _final_prompt(article, length, style):
    return (
        "Summarize the article below.\n\n"
        f"Length: {LENGTHS[length]}\n"
        f"Shape: {FORMATS[style]}\n\n"
        "Article:\n"
        f"{article}"
    )


def _partial_prompt(article, index, total):
    return (
        f"This is part {index} of {total} of a longer article. "
        "List the concrete facts in this part as short bullet points. "
        "Do not say that the text is only a part.\n\n"
        f"{article}"
    )


def _reduce_prompt(partials, length, style):
    joined = "\n\n".join(f"Part {i}:\n{part}" for i, part in enumerate(partials, 1))
    return (
        "Combine these partial notes into one summary of the whole article. "
        "Drop repetition. Do not add facts.\n\n"
        f"Length: {LENGTHS[length]}\n"
        f"Shape: {FORMATS[style]}\n\n"
        f"{joined}"
    )


def summarize(settings, text, length, style, _retried=False):
    if length not in LENGTHS or style not in FORMATS:
        raise SummaryError("Unknown length or format")
    parts = chunk_text(text)
    if len(parts) > 6:
        parts = parts[:6]
        parts[-1] += "\n\n[The rest of the article was omitted because it was too long.]"
    num_ctx = _ctx_for(max(parts, key=len))
    num_predict = PREDICT[length]
    try:
        if len(parts) == 1:
            summary = _chat(settings, _final_prompt(parts[0], length, style), num_ctx, num_predict)
            return summary, 1
        partials = []
        for index, part in enumerate(parts, 1):
            partials.append(
                _chat(settings, _partial_prompt(part, index, len(parts)), num_ctx, 400)
            )
        summary = _chat(
            settings,
            _reduce_prompt(partials, length, style),
            _ctx_for("\n".join(partials)),
            num_predict,
        )
        return summary, len(parts)
    except SummaryError as exc:
        if not _retried and _gpu_failure(str(exc)):
            log.warning("model failed on the GPU, restarting it once: %s", exc)
            from brief import engines

            engines.restart_current(settings)
            return summarize(settings, text, length, style, _retried=True)
        raise
