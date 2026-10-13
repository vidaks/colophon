"""Language model candidate adjudication using Claude Haiku.

Supports two authentication paths: the Anthropic Messages API using ANTHROPIC_API_KEY,
or the local `claude` CLI tool using existing login credentials.
The model selects only among supplied candidates and cannot create new identifiers.
The caller validates the chosen ID against the candidate set.
"""
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

MODEL = os.environ.get("COLOPHON_MODEL") or "claude-haiku-5-5"
API = "https://api.anthropic.com/v1/messages"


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
    req = urllib.request.Request(
        API, data=json.dumps(body).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
    )
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=120) as response:
                resp = json.load(response)
            for block in resp.get("content", []):
                if block.get("type") == "tool_use":
                    return block["input"]
            raise RuntimeError("no tool_use block in Haiku response")
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 4:
                retry_after = e.headers.get("Retry-After")
                sleep_time = int(retry_after) if (retry_after and retry_after.isdigit()) else (2 ** attempt * 2)
                time.sleep(sleep_time)
                continue
            raise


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
