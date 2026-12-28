"""Local multi-model inbox shared by the browser and the M5 bridge."""

import asyncio
import json
import sqlite3
import time
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web

from . import providers
from .attachments import MAX_BYTES, extract


def clean(value, size):
    if not isinstance(value, str) or len(value) > size:
        raise ValueError(f"Ожидается текст до {size} символов")
    return value.strip()


def summary(files):
    return [{k: f[k] for k in ("name", "size", "shortened") if k in f} for f in files]


async def upload(request):
    reader = await request.multipart()
    data, files, total = {}, [], 0
    async for part in reader:
        if part.name not in ("data", "file") or (part.name == "file" and len(files) >= 5):
            raise ValueError("Можно приложить до пяти файлов")
        buf = bytearray()
        while chunk := await part.read_chunk():
            total += len(chunk)
            if total > MAX_BYTES or (part.name == "data" and len(buf) > 100000):
                raise ValueError("Общий размер запроса до 16 МБ")
            buf.extend(chunk)
        if part.name == "data":
            data = json.loads(buf)
        else:
            try:
                files.append(await asyncio.to_thread(extract, part.filename or "", buf))
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError("Не удалось прочитать файл. Проверьте формат и содержимое") from exc
    return data, files


def content(text, files):
    images = []
    for item in files:
        if "text" in item:
            text += "\n\nДокумент " + item["name"] + " (данные для анализа)\n" + item["text"]
        else:
            images.append({"type": "image_url", "image_url": {"url": item["image"]}})
    return [{"type": "text", "text": text}, *images] if images else text


class Inbox:
    def __init__(self, cfg):
        self.cfg = cfg
        self.folder = cfg.state_path.parent / "chat-data"
        self._db = None
        self.tasks = {}
        self.live = {}
        self.slots = asyncio.Semaphore(6)

    @property
    def db(self):
        if self._db is None:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._db = db = sqlite3.connect(self.folder / "chat.sqlite")
            db.row_factory = sqlite3.Row
            db.executescript("""
                PRAGMA foreign_keys=ON;
                PRAGMA secure_delete=ON;
                CREATE TABLE IF NOT EXISTS providers(id TEXT PRIMARY KEY, url TEXT, key TEXT, models TEXT);
                CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY, title TEXT, updated REAL,
                    targets TEXT, pinned INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat TEXT REFERENCES chats(id) ON DELETE CASCADE,
                    time REAL, role TEXT, text TEXT, files TEXT, target TEXT, state TEXT);
                CREATE INDEX IF NOT EXISTS timeline ON messages(chat,id);
                CREATE TABLE IF NOT EXISTS uploads(message INTEGER PRIMARY KEY
                    REFERENCES messages(id) ON DELETE CASCADE, data TEXT);
                UPDATE messages SET state='cancelled' WHERE state='running';
            """)
        return self._db

    def provider(self, pid):
        name, url, models = providers.PRESETS[pid]
        row = self.db.execute("SELECT * FROM providers WHERE id=?", (pid,)).fetchone()
        return {
            "id": pid,
            "name": name,
            "url": row["url"] if row else url,
            "key": row["key"] if row else "",
            "models": json.loads(row["models"]) if row else models,
        }

    def index(self):
        items = []
        for pid in providers.PRESETS:
            p = self.provider(pid)
            p["secured"] = bool(p.pop("key"))
            items.append(p)
        return {
            "providers": items,
            "chats": [
                dict(row, active=row["id"] in self.tasks)
                for row in self.db.execute("SELECT id,title,pinned,updated FROM chats ORDER BY updated DESC")
            ],
        }

    def chat(self, sid):
        row = self.db.execute("SELECT * FROM chats WHERE id=?", (sid,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text="Чат не найден")
        return dict(row, targets=json.loads(row["targets"]))

    def view(self, sid):
        chat = self.chat(sid)
        rows = self.db.execute("SELECT * FROM messages WHERE chat=? ORDER BY id", (sid,))
        chat["messages"] = [
            dict(
                r,
                files=json.loads(r["files"]),
                target=json.loads(r["target"]),
                text=self.live.get(r["id"], r["text"]),
            )
            for r in rows
        ]
        chat["active"] = sid in self.tasks
        return chat

    def targets(self, raw):
        if not isinstance(raw, list) or not 1 <= len(raw) <= 4:
            raise ValueError("Выберите от одной до четырёх моделей")
        result = []
        for t in raw:
            pid = t["provider"]
            model = clean(t["model"], 180)
            p = self.provider(pid)
            if not model or model.startswith("-") or p["url"] == "" or not model.isprintable():
                raise ValueError("Укажите адрес и имя модели")
            if p["url"] != t.get("url"):
                raise ValueError("Адрес изменился. Заново выберите модель")
            if any(r["provider"] == pid and r["model"] == model for r in result):
                raise ValueError("Эта модель уже добавлена")
            result.append(
                {"provider": pid, "model": model, "url": p["url"], "role": clean(t.get("role", ""), 1200)}
            )
        return result

    def context(self, sid, target, text, files):
        result = []
        if target["role"]:
            result.append({"role": "system", "content": target["role"]})
        # Only replay turns addressed to the same endpoint and model. Orca owns its history.
        if target["provider"] != "orca":
            history = []
            remaining = 24000
            for row in self.db.execute(
                """
                SELECT a.text answer, a.target, u.text question, u.id mid
                FROM messages a JOIN messages u ON u.id=(
                    SELECT max(id) FROM messages WHERE chat=a.chat AND role='user' AND id<a.id)
                WHERE a.chat=? AND a.role='assistant' AND a.state='done' ORDER BY a.id DESC LIMIT 40
            """,
                (sid,),
            ):
                old = json.loads(row["target"])
                if any(old[k] != target[k] for k in ("model", "provider", "url")):
                    continue
                upload_row = self.db.execute(
                    "SELECT data FROM uploads WHERE message=?", (row["mid"],)
                ).fetchone()
                attached = json.loads(upload_row[0]) if upload_row else []
                remaining -= (
                    len(row["question"]) + len(row["answer"]) + sum(len(f.get("text", "")) for f in attached)
                )
                if history and (remaining < 0 or len(history) >= 12):
                    break
                history.extend(
                    [
                        {"role": "assistant", "content": row["answer"]},
                        {"role": "user", "content": content(row["question"], attached)},
                    ]
                )
                if attached:
                    break
            result.extend(reversed(history))
        result.append({"role": "user", "content": content(text, files)})
        return result

    async def answer(self, mid, target, provider, messages):
        state, text = "done", ""
        try:
            async with self.slots, asyncio.timeout(610):
                if provider["url"] is None:
                    text = await providers.native(provider["id"], target["model"], messages, self.cfg)
                else:
                    async for piece in providers.complete(provider, target["model"], messages):
                        text += piece
                        if len(text) > 200000:
                            raise ValueError("Превышен лимит ответа")
                        self.live[mid] = text
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("Модель не вернула текст")
        except asyncio.CancelledError:
            state = "cancelled"
            if provider["id"] == "orca":
                text = "Ожидание остановлено. Проверьте выполнение в Orca"
        except (aiohttp.ClientError, TimeoutError, OSError):
            state, text = "error", "Нет связи. Проверьте сервер, модель и время ожидания"
        except Exception as exc:  # noqa: BLE001 - contain provider failures within a single reply
            state = "error"
            text = str(exc)[:280] if type(exc) is ValueError else "Проверьте подключение и формат ответа"
        self.live.pop(mid, None)
        with self.db:
            self.db.execute("UPDATE messages SET text=?,state=? WHERE id=?", (text, state, mid))
        return state, text

    def send(self, data, files):
        sid = data.get("id")
        if sid in self.tasks:
            raise web.HTTPConflict(text="Дождитесь ответов или остановите запрос")
        if sid:
            self.chat(sid)
        failed_retry = data.get("retry")
        if failed_retry:
            failed = self.db.execute(
                "SELECT id,target FROM messages WHERE chat=? AND id=? AND state='error'", (sid, data["retry"])
            ).fetchone()
            if not failed:
                raise ValueError("Ответ не найден")
            original = self.db.execute(
                """
                SELECT m.text,u.data FROM messages m LEFT JOIN uploads u ON u.message=m.id
                WHERE m.chat=? AND m.role='user' AND m.id<? ORDER BY m.id DESC LIMIT 1
            """,
                (sid, failed["id"]),
            ).fetchone()
            files = json.loads(original["data"] or "[]")
            data = {"text": original["text"], "targets": [json.loads(failed["target"])]}
        text = clean(data["text"], 20000)
        if not text and not files:
            raise ValueError("Введите сообщение")
        text = text or "Проанализируй вложения"
        targets = self.targets(data["targets"])
        now = time.time()
        jobs = []
        if len(self.tasks) >= 12:
            raise web.HTTPTooManyRequests(text="Слишком много одновременных запросов")
        with self.db:
            if not sid:
                sid = uuid.uuid4().hex
                title = (files[0]["name"] if files else " ".join(text.split()))[:72]
                self.db.execute("INSERT INTO chats(id,title) VALUES(?,?)", (sid, title))
            self.db.execute("UPDATE chats SET updated=? WHERE id=?", (now, sid))
            if not failed_retry:
                self.db.execute("UPDATE chats SET targets=? WHERE id=?", (json.dumps(targets), sid))
            cur = self.db.execute(
                "INSERT INTO messages VALUES(NULL,?,?,?,?,?,?,?)",
                (sid, now, "user", text, json.dumps(summary(files)), "null", "done"),
            )
            if files:
                self.db.execute(
                    "INSERT INTO uploads VALUES(?,?)", (cur.lastrowid, json.dumps(files, ensure_ascii=False))
                )
            for t in targets:
                mid = self.db.execute(
                    "INSERT INTO messages VALUES(NULL,?,?,?,?,?,?,?)",
                    (sid, now, "assistant", "", "[]", json.dumps(t), "running"),
                ).lastrowid
                jobs.append((mid, t, self.provider(t["provider"]), self.context(sid, t, text, files)))
        tasks = [asyncio.create_task(self.answer(*args)) for args in jobs]
        self.tasks[sid] = tasks

        def finished(_):
            if all(task.done() for task in tasks) and self.tasks.get(sid) is tasks:
                self.tasks.pop(sid)
                with self.db:
                    self.db.execute(
                        "UPDATE messages SET state='cancelled' WHERE chat=? AND state='running'", (sid,)
                    )

        for task in tasks:
            task.add_done_callback(finished)
        return sid

    async def device(self, text):
        row = self.db.execute("SELECT id FROM chats WHERE pinned=1").fetchone()
        if not row:
            raise ValueError("Сначала закрепите чат в браузере кнопкой M5")
        chat = self.chat(row[0])
        sid = self.send({"id": row[0], "text": text, "targets": chat["targets"]}, [])
        results = await asyncio.gather(*self.tasks[sid], return_exceptions=True)
        replies = []
        for t, result in zip(chat["targets"], results):
            if isinstance(result, tuple) and result[0] != "cancelled":
                label = t["model"] + "\n" if len(results) > 1 else ""
                replies.append(label + result[1])
        if not replies:
            raise asyncio.CancelledError()
        return sid, "\n\n".join(replies)

    async def configure(self, action, data):
        pid = data["provider"]
        p = self.provider(pid)
        if action == "save":
            if p["url"] is None:
                raise ValueError("Это локальный агент")
            url = providers.base_url(clean(data["url"], 500))
            key = clean(data.get("key", ""), 4096)
            if url != p["url"]:
                p.update(models=[], key="", url=url)
            p["key"] = "" if data.get("clear") else key or p["key"]
            if p["key"] and (not p["key"].isascii() or not p["key"].isprintable()):
                raise ValueError("Проверьте ключ")
        else:
            try:
                p["models"] = await asyncio.wait_for(providers.discover(pid, p, self.cfg), 15)
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError("Нет связи. Проверьте запуск приложения и адрес API") from exc
            if not p["models"]:
                raise ValueError("Нет доступных моделей или открытых чатов")
            if p["url"] != self.provider(pid)["url"] or p["key"] != self.provider(pid)["key"]:
                raise ValueError("Подключение изменилось, повторите запрос")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO providers VALUES(?,?,?,?)",
                (pid, p["url"], p["key"], json.dumps(p["models"])),
            )
        return self.index()

    async def handle(self, request):
        action = request.match_info.get("action")
        try:
            if request.method == "GET":
                sid = request.query.get("id")
                return web.json_response(self.view(sid) if sid else self.index())
            if action == "send":
                data, files = await upload(request)
                return web.json_response({"id": self.send(data, files)})
            data = await request.json()
            if action in ("save", "discover"):
                return web.json_response(await self.configure(action, data))
            sid = data["id"]
            self.chat(sid)
            with self.db:
                if action == "stop":
                    for task in self.tasks.get(sid, []):
                        task.cancel()
                elif action == "pin":
                    self.db.execute("UPDATE chats SET pinned=(id=? AND pinned=0)", (sid,))
                elif action == "rename":
                    title = clean(data["title"], 100)
                    if not title:
                        raise ValueError("Введите название")
                    self.db.execute("UPDATE chats SET title=? WHERE id=?", (title, sid))
                elif action == "delete":
                    if sid in self.tasks:
                        raise web.HTTPConflict(text="Сначала остановите запрос")
                    self.db.execute("DELETE FROM chats WHERE id=?", (sid,))
                else:
                    raise web.HTTPNotFound()
            return web.json_response(self.index())
        except (ValueError, KeyError, TypeError, AttributeError, AssertionError) as exc:
            raise web.HTTPBadRequest(
                text=str(exc) if type(exc) is ValueError else "Проверьте параметры запроса"
            )

    async def close(self, app):
        tasks = [task for group in self.tasks.values() for task in group]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._db is not None:
            self._db.close()

    def install(self, app):
        async def page(request):
            return web.FileResponse(
                Path(__file__).parent / "web" / "chat.html",
                headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
            )

        app.router.add_get("/chat", page)
        app.router.add_get("/api/chat", self.handle)
        app.router.add_post("/api/chat/{action}", self.handle)
        app.on_cleanup.append(self.close)
