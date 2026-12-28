import asyncio
import io
import json

import pytest
from aiohttp import FormData, web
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
        "/api/chat/save", headers=AUTH, json={"provider": "lm", "url": url, "key": "private-secret"}
    )
    assert resp.status == 200 and "private-secret" not in await resp.text()
    yield client, url, calls
    release.set()


async def send(setup, models, sid="", files=(), **kwargs):
    client, url, _ = setup
    form = FormData()
    targets = [{"provider": "lm", "url": url, "model": m, "role": "role " + m} for m in models]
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


async def test_auth_and_discovery(setup):
    client, url, _ = setup
    assert (await client.get("/api/chat")).status == 401
    assert (await client.get("/chat")).status == 200
    r = await client.post("/api/chat/discover", headers=AUTH, json={"provider": "lm"})
    assert (await r.json())["providers"][0]["models"] == ["test"]
    r = await client.post(
        "/api/chat/save", headers=AUTH, json={"provider": "lm", "url": "http://example.org"}
    )
    assert r.status == 400
    r = await client.post("/api/chat/save", headers=AUTH, json={"provider": "lm", "url": url + "/new"})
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
    assert [c for c in calls if c["model"] == "a"][-1]["messages"][2]["content"] == "from a"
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
    r = await other.post("/api/text", headers=AUTH, json={"mode": "codex", "text": "m5 next"})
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
        archive.writestr("word/document.xml", "<document><p><t>Привет</t></p></document>")
    assert extract("report.docx", doc.getvalue())["text"] == "Привет"
