"""Fixed native adapters and OpenAI-compatible chat endpoints."""

import asyncio
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

import aiohttp
from yarl import URL

from .agent import agent_env, find_codex

PRESETS = {
    "lm": ("LM Studio", "http://127.0.0.1:1234/v1", []),
    "ollama": ("Ollama", "http://127.0.0.1:11434/v1", []),
    "unsloth": ("Unsloth Studio", "http://127.0.0.1:8888/v1", []),
    "deepseek": (
        "DeepSeek",
        "https://api.deepseek.com",
        ["deepseek-flash", "deepseek-v4-pro"],
    ),
    "custom": ("Другой API", "", []),
    "codex": ("Codex CLI", None, ["default"]),
    "harness": ("DeepSeek Harness", None, ["headless"]),
    "orca": ("Orca", None, []),
}


def base_url(value):
    url = URL(value.strip())
    if (
        not url.host
        or url.user is not None
        or url.query_string
        or url.fragment
        or not (
            url.scheme == "https"
            or (url.scheme == "http" and url.host in ("127.0.0.1", "localhost", "::1"))
        )
    ):
        raise ValueError("Укажите URL HTTPS или локальный HTTP")
    return str(url).rstrip("/")


def headers(provider):
    key = provider.get("key")
    return {"Authorization": "Bearer " + key} if key else {}


def check(response):
    if response.status != 200:
        hint = {
            401: "проверьте ключ",
            403: "нет доступа",
            404: "проверьте адрес и модель",
            400: "проверьте размер контекста и поддержку файлов",
            429: "лимит запросов",
        }.get(response.status, "проверьте сервер модели")
        raise ValueError(f"HTTP {response.status} · {hint}")


async def discover(pid, provider, cfg):
    if pid == "codex":
        await asyncio.to_thread(find_codex, cfg.codex_bin)
        return ["default"]
    if pid == "harness":
        harness_command()
        return ["headless"]
    if pid == "orca":
        result = await orca("list")
        agents = result if isinstance(result, list) else result.get("agents", [])
        ids = [
            a.get("orcaSessionId") or a.get("sessionId") or a.get("id", "")
            for a in agents
            if a.get("kind", a.get("type")) != "terminal"
        ]
        return [s for s in ids if s.startswith("orca_session_id:")]
    async with (
        aiohttp.ClientSession(headers=headers(provider)) as client,
        client.get(provider["url"] + "/models", allow_redirects=False) as response,
    ):
        check(response)
        models = (await response.json(content_type=None))["data"]
        return list(
            dict.fromkeys(m["id"] for m in models if "embedding" not in m["id"].lower())
        )[:200]


async def complete(provider, model, messages, usage=None, include_usage=True):
    payload = {"model": model, "messages": messages, "stream": True}
    if include_usage and usage is not None:
        payload["stream_options"] = {"include_usage": True}
    async with (
        aiohttp.ClientSession(
            headers=headers(provider),
            timeout=aiohttp.ClientTimeout(total=600, sock_connect=10),
            read_bufsize=512 * 1024,
        ) as client,
        client.post(
            provider["url"] + "/chat/completions", json=payload, allow_redirects=False
        ) as response,
    ):
        if response.status in (400, 422) and "stream_options" in payload:
            response.close()
            async for part in complete(provider, model, messages, usage, False):
                yield part
            return
        check(response)
        if response.content_type == "application/json":
            body = await response.json()
            if usage is not None:
                usage.update(body.get("usage") or {})
            yield body["choices"][0]["message"]["content"]
            return
        async for line in response.content:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                return
            chunk = json.loads(data)
            if usage is not None:
                usage.update(chunk.get("usage") or {})
            if chunk.get("error"):
                raise ValueError("Сервер прервал генерацию")
            if chunk.get("choices"):
                choice = chunk["choices"][0]
                yield choice.get("delta", {}).get("content") or ""
                if choice.get("finish_reason") == "length":
                    yield "\n[достигнут лимит модели]"


async def process(args, *, prompt="", cwd=None, env=None):
    child = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    try:
        out, _ = await child.communicate(prompt.encode())
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    if child.returncode:
        raise ValueError(
            "Агент недоступен. Проверьте запуск и авторизацию в его приложении"
        )
    return out.decode("utf-8", "replace").strip()


def harness_command():
    path = shutil.which("dsh")
    if path and Path(path).suffix.lower() not in (".cmd", ".bat"):
        return [path, "--profile", "headless"], None
    root = Path(os.getenv("M5_DSH_DIR", Path.home() / "deepseek-harness"))
    if (root / "apps/cli/src/bin.ts").is_file() and shutil.which("node"):
        return [
            "node",
            "--import",
            "tsx/esm",
            "apps/cli/src/bin.ts",
            "--profile",
            "headless",
        ], root
    raise ValueError("Установите dsh или задайте M5_DSH_DIR")


async def orca(*args):
    exe = (
        shutil.which("orca")
        or Path(os.getenv("LOCALAPPDATA", "")) / "Programs/orca/resources/bin/orca.exe"
    )
    if not Path(exe).is_file() or Path(exe).suffix.lower() in (".cmd", ".bat"):
        raise ValueError("Установите Orca CLI")
    raw = await process([exe, "agent", *args, "--json", "--environment", "local"])
    data = json.loads(raw)
    if not data.get("ok", True):
        raise ValueError("Проверьте, что Orca запущена и чат доступен")
    return data.get("result", data)


async def native(pid, model, messages, cfg):
    if any(isinstance(m["content"], list) for m in messages):
        raise ValueError("Для изображений выберите API с поддержкой зрения")
    prompt = "\n\n".join(m["role"] + "\n" + m["content"] for m in messages)
    if pid == "harness":
        args, root = harness_command()
        return await process(args, prompt=prompt, cwd=root)
    if pid == "codex":
        exe = await asyncio.to_thread(find_codex, cfg.codex_bin)
        with tempfile.TemporaryDirectory() as work:
            args = [
                exe,
                "exec",
                "--ephemeral",
                "--ignore-user-config",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "--effort",
                "low",
            ]
            if model != "default":
                args.extend(["--model", model])
            return await process(
                [*args, "-"], prompt=prompt, cwd=work, env=agent_env(cfg.proxy)
            )
    if not re.fullmatch(r"orca_session_id:[\w-]{1,120}", model):
        raise ValueError("Нужен ID чата Orca вида orca_session_id:…")
    if len(prompt) > 14000:
        raise ValueError("Слишком длинное сообщение для Orca")
    receipt = await orca("send", model, prompt)
    status = await orca("wait", receipt["requestId"], "--timeout", "540")
    if status.get("outcome") != "success":
        raise ValueError(
            "Orca приняла запрос, ответ не подтверждён. Проверьте вкладку агента"
        )
    result = await orca("read", model, "--limit", "8")
    entries = result.get("entries") or result.get("messages") or []
    for entry in reversed(entries):
        if entry.get("role") in ("assistant", "agent"):
            return entry.get("text") or entry.get("content")
        if entry.get("role") == "user":
            break
    raise ValueError("Проверьте ответ в чате Orca")
