import asyncio
import io
import json

import pytest
from aiohttp import FormData, web
from m5bridge import local_tools
from m5bridge.attachments import extract
from m5bridge.config import Config
from m5bridge.server import BRIDGE_KEY, create_app
from openpyxl import Workbook
from PIL import Image

AUTH = {"Authorization": "Bearer example-token-for-tests"}


@pytest.fixture
async def setup(tmp_path, aiohttp_client, aiohttp_server):
    calls = []
    release = asyncio.Event()

    async def models(request):
        return web.json_response({"data": [{"id": "test"}, {"id": "embedding-x"}]})

    async def chat(request):
        data = await request.json()
        calls.append(data)
        if data["model"] == "agent":
            text = (
                "ok"
                if len(data["messages"]) > 2
                else json.dumps({"tool": "write", "file": "notes.txt", "text": "test"})
            )
            return web.json_response(
                {
                    "choices": [{"message": {"content": text}}],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 6},
                }
            )
        if data["model"] == "legacy" and "stream_options" in data:
            return web.Response(status=422)
        if data["model"] == "broken":
            return web.Response(status=401)
        if data["model"] == "slow":
            await release.wait()
        if data["model"] == "json":
            return web.json_response({"choices": [{"message": {"content": "ok"}}]})
        reply = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await reply.prepare(request)
        for word in ("from ", data["model"]):
            line = json.dumps({"choices": [{"delta": {"content": word}}]})
            await reply.write(f"data: {line}\n\n".encode())
        if data["model"] == "meter":
            await reply.write(
                b'data: {"choices":[],"usage":{"completion_tokens":12}}\n\n'
            )
        await reply.write(b"data: [DONE]\n\n")
        return reply

    api = web.Application()
    api.router.add_post("/v1/chat/completions", chat)
    api.router.add_get("/v1/models", models)
    remote = await aiohttp_server(api)
    cfg = Config(token=AUTH["Authorization"][7:], state_path=tmp_path / "state.json")
    client = await aiohttp_client(create_app(cfg, {}, None, None))
    url = str(remote.make_url("/v1"))
    resp = await client.post(
        "/api/chat/save",
        headers=AUTH,
        json={"provider": "lm", "url": url, "key": "private-secret"},
    )
    assert resp.status == 200 and "private-secret" not in await resp.text()
    yield client, url, calls
    release.set()


async def send(setup, models, sid="", files=(), agent=False, **kwargs):
    client, url, _ = setup
    form = FormData()
    targets = [
        {"provider": "lm", "url": url, "model": m, "role": "role " + m} for m in models
    ]
    for t in targets:
        t["agent"] = agent
    form.add_field(
        "data",
        json.dumps(dict(id=sid, text="Проверка", targets=targets, **kwargs)),
        content_type="application/json",
    )
    for name, file in files:
        form.add_field("file", file, filename=name)
    r = await client.post("/api/chat/send", headers=AUTH, data=form)
    assert r.status == 200, await r.text()
    return (await r.json())["id"]


async def result(client, sid):
    for _ in range(100):
        r = await client.get("/api/chat?id=" + sid, headers=AUTH)
        data = await r.json()
        if not data["active"]:
            return data["messages"]
        await asyncio.sleep(0.01)
    pytest.fail("timeout")


@pytest.mark.parametrize("allow", [True, False])
async def test_approval(setup, tmp_path, allow):
    client, _, calls = setup
    sid = await send(setup, ["agent"], agent=True)
    path = tmp_path / "chat-data/workspaces/lm/notes.txt"
    for _ in range(100):
        response = await client.get("/api/chat?id=" + sid, headers=AUTH)
        msg = (await response.json())["messages"][-1]
        if msg["approval"]:
            break
        await asyncio.sleep(0.01)
    assert not path.exists()
    assert msg["approval"]["action"]["file"] == "notes.txt"
    assert (await (await client.get("/api/chat", headers=AUTH)).json())["running"][0][
        "waiting"
    ]
    body = {"id": sid, "message": msg["id"], "nonce": "wrong", "allow": allow}
    url = "/api/chat/decision"
    assert (await client.post(url, headers=AUTH, json=body)).status == 409
    body["nonce"] = msg["approval"]["nonce"]
    assert (await client.post(url, json=body)).status == 401
    assert (await client.post(url, headers=AUTH, json=body)).status == 200
    msg = (await result(client, sid))[-1]
    assert (await client.post(url, headers=AUTH, json=body)).status == 409
    assert msg["state"] == "done" and not msg["stats"]["estimated"]
    if allow:
        assert (
            path.read_text() == "test"
            and "notes.txt" in calls[-1]["messages"][-1]["content"]
        )
        assert (
            msg["text"] == "ok"
            and msg["stats"]["output"] == 12
            and msg["stats"]["input"] == 30
        )
        assert msg["stats"]["steps"] == ["write notes.txt"]
    else:
        assert not path.exists() and len(calls) == 1


async def test_agent_opt_in_and_counts(setup):
    client, _, _ = setup
    sid = await send(setup, ["agent", "meter", "legacy"])
    _, plain, meter, legacy = await result(client, sid)
    assert "notes.txt" in plain["text"] and not plain["approval"]
    assert meter["stats"]["output"] == 12 and not meter["stats"]["estimated"]
    assert legacy["stats"]["estimated"] and legacy["text"] == "from legacy"


def test_workspace(tmp_path):
    folder = tmp_path / "chat-data/workspaces/lm"
    local_tools.run(folder, {"tool": "write", "file": "a.txt", "text": "Привет"})
    assert local_tools.run(folder, {"tool": "read", "file": "a.txt"}) == "Привет"
    assert json.loads(local_tools.run(folder, {"tool": "list"})) == ["a.txt"]


def test_reject_hardlink(tmp_path):
    folder = tmp_path / "chat-data/workspaces/lm"
    local_tools.run(folder, {"tool": "write", "file": "a.txt", "text": "test"})
    link = folder / "second.txt"
    try:
        link.hardlink_to(folder / "a.txt")
    except OSError as exc:
        if getattr(exc, "winerror", None) in (1, 50):
            pytest.skip("This filesystem cannot create hardlinks")
        raise
    with pytest.raises(ValueError):
        local_tools.run(folder, {"tool": "read", "file": "second.txt"})


async def test_active_map_and_stop(setup, tmp_path):
    client, _, _ = setup
    sid = await send(setup, ["agent"], agent=True)
    for _ in range(100):
        data = await (await client.get("/api/activity")).json()
        if data["network"]["lm"]["waiting"]:
            break
        await asyncio.sleep(0.01)
    assert data["network"]["lm"]["active"] == 1 and data["network"]["lm"]["waiting"]
    assert "private-secret" not in json.dumps(data) and "notes.txt" not in json.dumps(
        data
    )
    await client.post("/api/chat/stop", headers=AUTH, json={"id": sid})
    assert (await result(client, sid))[-1]["state"] == "cancelled"
    assert not (tmp_path / "chat-data/workspaces/lm/notes.txt").exists()
    data = await (await client.get("/api/activity")).json()
    assert data["network"]["lm"]["active"] == 0
    assert data["network"]["lm"]["result"]["state"] == "cancelled"


def test_tool_boundaries():
    assert not local_tools.eligible({"id": "lm", "url": "https://example.com/v1"})
    assert not local_tools.eligible({"id": "custom", "url": "http://localhost/v1"})
    for op in [
        {"tool": "read", "file": "../a.txt"},
        {"tool": "write", "file": "a.cmd", "text": ""},
        {"tool": "terminal", "command": "bash pwd && ls"},
        {"tool": "list", "path": "/"},
    ]:
        with pytest.raises(ValueError):
            local_tools.parse(json.dumps(op))


async def test_auth_and_discovery(setup):
    client, url, _ = setup
    assert (await client.get("/api/chat")).status == 401
    assert (await client.get("/chat")).status == 200
    r = await client.post("/api/chat/discover", headers=AUTH, json={"provider": "lm"})
    assert (await r.json())["providers"][0]["models"] == ["test"]
    r = await client.post(
        "/api/chat/save",
        headers=AUTH,
        json={"provider": "lm", "url": "http://example.org"},
    )
    assert r.status == 400
    r = await client.post(
        "/api/chat/save", headers=AUTH, json={"provider": "lm", "url": url + "/new"}
    )
    assert not (await r.json())["providers"][0]["secured"]


async def test_parallel_context_and_retry(setup):
    client, _, calls = setup
    image = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(image, "PNG")
    sid = await send(
        setup,
        ["a", "b", "broken", "json"],
        files=[("test.png", image.getvalue()), ("test.csv", b"name,count\nA,42")],
    )
    messages = await result(client, sid)
    assert [r["text"] for r in messages[1:3]] == ["from a", "from b"]
    assert messages[3]["state"] == "error" and messages[4]["text"] == "ok"
    for data in calls:
        system, user = data["messages"]
        assert system["content"] == "role " + data["model"]
        assert "A,42" in user["content"][0]["text"]
        assert user["content"][1]["image_url"]["url"].startswith("data:image/jpeg;")
    await send(setup, ["a", "new"], sid)
    await result(client, sid)
    assert len(next(c for c in calls if c["model"] == "new")["messages"]) == 2
    assert [c for c in calls if c["model"] == "a"][-1]["messages"][2][
        "content"
    ] == "from a"
    await send(setup, [], sid, retry=messages[3]["id"])
    await result(client, sid)
    assert calls[-1]["model"] == "broken"


async def test_m5_model_switch_restart_delete(setup, aiohttp_client):
    client, _, calls = setup
    sid = await send(setup, ["qwen/qwen3-vl-8b"])
    await result(client, sid)
    await client.post("/api/chat/pin", headers=AUTH, json={"id": sid})
    selected = "qwen/qwen3.8-27b"
    await send(setup, [selected], sid)
    messages = await result(client, sid)
    assert [m["target"]["model"] for m in messages if m["role"] == "assistant"] == [
        "qwen/qwen3-vl-8b",
        selected,
    ]
    cfg = client.app[BRIDGE_KEY].cfg
    await client.close()
    other = await aiohttp_client(create_app(cfg, {}, None, None))
    r = await other.post(
        "/api/text", headers=AUTH, json={"mode": "codex", "text": "m5 next"}
    )
    job = other.app[BRIDGE_KEY].jobs[(await r.json())["job"]]
    await job.task
    assert job.reply == "from " + selected and job.session == sid
    assert calls[-1]["model"] == selected
    assert calls[-1]["messages"][-1]["content"] == "next"
    assert len(await result(other, sid)) == 6
    await other.post("/api/chat/delete", headers=AUTH, json={"id": sid})
    assert (await other.get("/api/chat?id=" + sid, headers=AUTH)).status == 404


async def test_cancel(setup):
    client, _, _ = setup
    sid = await send(setup, ["slow"])
    await client.post("/api/chat/stop", headers=AUTH, json={"id": sid})
    assert (await result(client, sid))[-1]["state"] == "cancelled"


def test_excel_and_limits():
    sheet = Workbook()
    sheet.active.append(["Результат", 42])
    buf = io.BytesIO()
    sheet.save(buf)
    assert "Результат\t42" in extract("test.xlsx", buf.getvalue())["text"]
    assert extract("test.txt", b"X" * 25000)["shortened"]
    with pytest.raises(ValueError):
        extract("bad.exe", b"data")


def test_pdf_docx():
    from zipfile import ZipFile

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=300)
    body = DecodedStreamObject()
    body.set_data(b"BT /F1 14 Tf 50 100 Td (Sales 42) Tj ET")
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    page[NameObject("/Contents")] = body
    pdf = io.BytesIO()
    writer.write(pdf)
    assert extract("report.pdf", pdf.getvalue())["text"] == "Sales 42"
    doc = io.BytesIO()
    with ZipFile(doc, "w") as archive:
        archive.writestr(
            "word/document.xml", "<document><p><t>Привет</t></p></document>"
        )
    assert extract("report.docx", doc.getvalue())["text"] == "Привет"


async def test_device_channels_and_voice(setup, monkeypatch):
    from unittest.mock import AsyncMock

    from m5bridge import providers, speech

    client, url, calls = setup
    bridge = client.app[BRIDGE_KEY]
    bridge.transcriber = AsyncMock()
    bridge.transcriber.transcribe.return_value = "три"
    monkeypatch.setattr(speech, "synthesize", AsyncMock(return_value=b"\x01\x00" * 24))

    async def discover(pid, p, cfg):
        return ["test", "other"] if pid == "lm" else []

    monkeypatch.setattr(providers, "discover", discover)
    endpoint = "/api/device/targets"
    assert (await client.get(endpoint)).status == 401
    assert (await client.post("/api/device/sample")).status == 401
    r = await client.get(endpoint, headers=AUTH)
    assert url not in await r.text() and "private-secret" not in await r.text()
    ids = {m["label"]: m["id"] for m in (await r.json())["targets"]}
    route = ids["LM test"]
    data = {"mode": "model", "text": "один", "target": route}
    assert (
        await client.post("/api/text", headers=AUTH, json=dict(data, target="stale"))
    ).status == 409

    async def wait(job, state="done"):
        for _ in range(200):
            if job.state in (state, "error"):
                break
            await asyncio.sleep(0.01)
        assert job.state == state, job.error

    async def send_to(**changes):
        r = await client.post("/api/text", headers=AUTH, json=dict(data, **changes))
        j = bridge.jobs[(await r.json())["job"]]
        await wait(j)
        return j

    first = await send_to()
    assert first.reply == "from test" and first.mode == "lm"
    other = await send_to(target=ids["LM other"])
    assert other.reply == "from other" and first.session != other.session
    assert (await send_to(text="два")).session == first.session
    assert len(calls[-1]["messages"]) > len(calls[0]["messages"])
    assert (await send_to(new=True)).session != first.session
    r = await client.post(
        "/api/voice?mode=model&target=" + route, headers=AUTH, data=bytes(32000)
    )
    job = bridge.jobs[(await r.json())["job"]]
    await wait(job, "confirm")
    path = "/api/jobs/" + job.id
    assert (await client.post(path + "/speech", headers=AUTH)).status == 409
    assert len(calls) == 4
    assert (await client.post(path + "/confirm", headers=AUTH)).status == 200
    await wait(job)
    r = await client.post(path + "/speech", headers=AUTH)
    assert r.status == 200 and r.headers["X-Sample-Rate"] == "24000"
    assert len(await r.read()) == 48
    speech.synthesize.assert_awaited_once_with("from test")


async def test_voice_privacy(monkeypatch):
    from unittest.mock import AsyncMock

    from m5bridge import speech

    monkeypatch.setenv("M5_TTS", "off")
    with pytest.raises(ValueError):
        await speech.synthesize("hello")
    monkeypatch.setenv("M5_TTS", "openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        await speech.synthesize("hello")
    monkeypatch.setenv("M5_TTS", "windows")
    monkeypatch.setattr(speech, "windows", AsyncMock(return_value=bytes(80)))
    await speech.synthesize(
        "hello https://example.org/secret " + chr(96) * 3 + "code" + chr(96) * 3
    )
    speech.windows.assert_awaited_once_with("hello …")
