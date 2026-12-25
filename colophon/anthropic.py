"""Language model calls for book identification.

`adjudicate` has a small model (Claude Haiku) choose among supplied candidates. It uses
the Anthropic Messages API with ANTHROPIC_API_KEY, or the local `claude` CLI tool with
existing login credentials. `ask_with_tool` lets a stronger model call one tool before it
answers, and needs the API key.
The caller validates every chosen ID against the candidates the model was shown.
"""
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

MODEL = os.environ.get("COLOPHON_MODEL") or "claude-haiku-5-5"
API = "https://api.anthropic.com/v1/messages"


class NoAnswer(RuntimeError):
    """The model finished without a usable answer, so asking again would cost the same again."""


def have_key():
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def adjudicate(system, user, schema):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return _via_api(system, user, schema, key.strip())
    return _via_cli(system, user, schema)


def _via_api(system, user, schema, key):
    tool = {"name": "submit", "description": "Submit the structured decision", "input_schema": schema}
    body = {
        "model": MODEL, "max_tokens": 1024, "system": system,
        "messages": [{"role": "user", "content": user}],
        "tools": [tool], "tool_choice": {"type": "tool", "name": "submit"},
    }
    for block in _post(body, key).get("content", []):
        if block.get("type") == "tool_use":
            return block["input"]
    raise RuntimeError("no tool_use block in Haiku response")


def _post(body, key, timeout=120):
    req = urllib.request.Request(
        API, data=json.dumps(body).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
    )
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            if e.code in (429, 529) and attempt < 4:
                retry_after = e.headers.get("Retry-After")
                sleep_time = int(retry_after) if (retry_after and retry_after.isdigit()) else (2 ** attempt * 2)
                time.sleep(sleep_time)
                continue
            raise


def ask_with_tool(model, system, user, schema, tool, run_tool, max_calls, usage):
    """Let `model` call `tool` up to `max_calls` times, then return its answer as a dict that
    follows `schema`. Adds the token counts to `usage`. Raises NoAnswer when the model stops
    without an answer; an HTTP error passes through, and a later attempt can succeed."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    messages, calls = [{"role": "user", "content": user}], 0
    while True:
        resp = _post({
            "model": model, "max_tokens": 16000, "system": system, "messages": messages,
            "tools": [tool], "tool_choice": {"type": "auto" if calls < max_calls else "none"},
            "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
        }, key.strip(), timeout=300)
        for field in ("input_tokens", "output_tokens"):
            usage[field] = usage.get(field, 0) + ((resp.get("usage") or {}).get(field) or 0)
        stop, content = resp.get("stop_reason"), resp.get("content") or []
        if stop == "end_turn":
            texts = [b["text"] for b in content if b.get("type") == "text"]
            try:
                return json.loads(texts[-1])
            except (IndexError, ValueError):
                raise NoAnswer(f"{model} gave no readable answer") from None
        requests = [b for b in content if b.get("type") == "tool_use"]
        if stop != "tool_use" or not requests or calls >= max_calls:
            raise NoAnswer(f"{model} stopped without an answer ({stop})")
        results = []
        for block in requests:
            result = {"type": "tool_result", "tool_use_id": block["id"]}
            if calls >= max_calls:
                result.update(content="No calls left. Answer with what you have.", is_error=True)
            else:
                calls += 1
                try:
                    result["content"] = run_tool(block["input"])
                except Exception as e:  # noqa: BLE001 — the model can try another call
                    result.update(content=f"failed: {str(e)[:200]}", is_error=True)
            results.append(result)
        # The API rejects a thinking block whose earlier messages were edited, so only append.
        messages += [{"role": "assistant", "content": content}, {"role": "user", "content": results}]


def _via_cli(system, user, schema):
    prompt = system + "\n\n" + user + "\n\nReturn ONLY the structured decision."
    p = subprocess.run(
        ["claude", "-p", prompt, "--model", MODEL, "--json-schema", json.dumps(schema),
         "--output-format", "json"],
        capture_output=True, text=True, timeout=180,
    )
    try:
        env = json.loads(p.stdout)
    except Exception:
        raise RuntimeError(f"claude CLI non-JSON: {p.stdout[:150]} {p.stderr[:150]}")
    so = env.get("structured_output")
    if isinstance(so, dict):
        return so
    r = env.get("result")
    if isinstance(r, str) and r.strip():
        return json.loads(r)
    raise RuntimeError(f"no structured_output from claude CLI (turns={env.get('num_turns')})")
