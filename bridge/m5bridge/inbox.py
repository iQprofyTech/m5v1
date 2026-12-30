"""Local multi-model inbox shared by the browser and the M5 bridge."""

import asyncio
import json
import sqlite3
import time
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web

from . import local_tools, providers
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
        if part.name not in ("data", "file") or (
            part.name == "file" and len(files) >= 5
        ):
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
                raise ValueError(
                    "Не удалось прочитать файл. Проверьте формат и содержимое"
                ) from exc
    return data, files


def content(text, files):
    images = []
    for item in files:
        if "text" in item:
            text += (
                "\n\nДокумент "
                + item["name"]
                + " (данные для анализа)\n"
                + item["text"]
            )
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
        self.pending = {}
        self.metrics = {}
        self.network = {}
        self.discovered = {}
        self.results = {}
        self.probe = None
        self.next_probe = 0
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
                CREATE TABLE IF NOT EXISTS device_chats(
                    route TEXT PRIMARY KEY, chat TEXT REFERENCES chats(id) ON DELETE CASCADE);
                CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat TEXT REFERENCES chats(id) ON DELETE CASCADE,
                    time REAL, role TEXT, text TEXT, files TEXT, target TEXT, state TEXT);
                CREATE INDEX IF NOT EXISTS timeline ON messages(chat,id);
                CREATE TABLE IF NOT EXISTS uploads(message INTEGER PRIMARY KEY
                    REFERENCES messages(id) ON DELETE CASCADE, data TEXT);
                CREATE TABLE IF NOT EXISTS metrics(message INTEGER PRIMARY KEY
                    REFERENCES messages(id) ON DELETE CASCADE, stats TEXT);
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
            p["tools"] = local_tools.eligible(p)
            if p["tools"] and (models := self.discovered.get((pid, p["url"]))):
                p["models"] = models
            items.append(p)
        return {
            "providers": items,
            "running": self.running(),
            "chats": [
                dict(row, active=row["id"] in self.tasks)
                for row in self.db.execute(
                    "SELECT id,title,pinned,updated FROM chats ORDER BY updated DESC"
                )
            ],
        }

    def running(self):
        return (
            [
                {
                    "id": row["chat"],
                    "provider": row["pid"],
                    "model": row["model"],
                    "waiting": row["id"] in self.pending,
                }
                for row in self.db.execute("""SELECT id,chat,json_extract(target,'$.provider') pid,
                json_extract(target,'$.model') model FROM messages WHERE state='running'""")
            ]
            if self.tasks
            else []
        )

    async def probe_network(self):
        async def check(pid):
            p = self.provider(pid)
            status = (
                "configured" if p["key"] or (pid == "custom" and p["url"]) else "setup"
            )
            count = len(p["models"])
            if local_tools.eligible(p) or pid in ("harness", "orca"):
                try:
                    found = await asyncio.wait_for(
                        providers.discover(pid, p, self.cfg), 3
                    )
                    count = len(found)
                    status = (
                        "installed"
                        if pid == "harness"
                        else "online"
                        if found
                        else "empty"
                    )
                    if local_tools.eligible(p) or pid == "orca":
                        self.discovered[pid, p["url"]] = found
                except (
                    aiohttp.ClientError,
                    OSError,
                    TimeoutError,
                    ValueError,
                    KeyError,
                    TypeError,
                    AttributeError,
                ):
                    status = "offline"
            self.network[pid] = {"name": p["name"], "status": status, "count": count}

        await asyncio.gather(
            *(check(pid) for pid in providers.PRESETS if pid != "codex")
        )

    def topology(self):
        if time.monotonic() >= self.next_probe and (
            not self.probe or self.probe.done()
        ):
            self.next_probe = time.monotonic() + 30
            self.probe = asyncio.create_task(self.probe_network())
        jobs = self.running()
        return {
            pid: dict(
                self.network.get(pid, {"name": name, "status": "checking"}),
                result=self.results.get(pid),
                active=sum(j["provider"] == pid for j in jobs),
                waiting=any(j["provider"] == pid and j["waiting"] for j in jobs),
            )
            for pid, (name, _, _) in providers.PRESETS.items()
        }

    def chat(self, sid):
        row = self.db.execute("SELECT * FROM chats WHERE id=?", (sid,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text="Чат не найден")
        return dict(row, targets=json.loads(row["targets"]))

    def view(self, sid):
        chat = self.chat(sid)
        rows = self.db.execute(
            """SELECT m.*, s.stats FROM messages m
            LEFT JOIN metrics s ON s.message=m.id WHERE chat=? ORDER BY id""",
            (sid,),
        )
        chat["messages"] = [
            dict(
                r,
                files=json.loads(r["files"]),
                target=json.loads(r["target"]),
                stats=self.metrics.get(r["id"]) or json.loads(r["stats"] or "null"),
                approval=self.pending[r["id"]][0] if r["id"] in self.pending else None,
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
            if (
                not model
                or model.startswith("-")
                or p["url"] == ""
                or not model.isprintable()
            ):
                raise ValueError("Укажите адрес и имя модели")
            if p["url"] != t.get("url"):
                raise ValueError("Адрес изменился. Заново выберите модель")
            if any(r["provider"] == pid and r["model"] == model for r in result):
                raise ValueError("Эта модель уже добавлена")
            agent = t.get("agent") is True
            if agent and not local_tools.eligible(p):
                raise ValueError("Инструменты доступны только для локального сервера")
            result.append(
                {
                    "provider": pid,
                    "model": model,
                    "url": p["url"],
                    "agent": agent,
                    "role": clean(t.get("role", ""), 1200),
                }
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
                    len(row["question"])
                    + len(row["answer"])
                    + sum(len(f.get("text", "")) for f in attached)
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

    async def generate(self, mid, target, provider, messages):
        stats = self.metrics[mid]
        if target["agent"]:
            instructions = local_tools.GUIDE + "\n" + target["role"]
            if messages[0]["role"] == "system":
                messages.pop(0)
            messages.insert(0, {"role": "system", "content": instructions})
        seconds = 0
        estimated = False
        produced = consumed = 0
        for step in range(6):
            start = time.monotonic()
            text = ""
            usage = {}
            self.live[mid] = ""
            async for piece in providers.complete(
                provider, target["model"], messages, usage
            ):
                text += piece
                if len(text) > 200000:
                    raise ValueError("Превышен лимит ответа")
                if not target["agent"]:
                    self.live[mid] = text
                stats.update(
                    output=produced + (len(text) + 2) // 3,
                    seconds=seconds + time.monotonic() - start,
                    estimated=True,
                )
            seconds += time.monotonic() - start
            count = usage.get("completion_tokens")
            exact = isinstance(count, int) and count >= 0
            produced += count if exact else (len(text) + 2) // 3
            consumed += int(usage.get("prompt_tokens") or 0)
            estimated = estimated or not exact
            stats.update(
                output=produced, input=consumed, estimated=estimated, seconds=seconds
            )
            obj = local_tools.parse(text) if target["agent"] else None
            if obj is None:
                return text
            if step == 5:
                raise ValueError("Достигнут предел в пять действий")
            folder = self.folder / "workspaces" / provider["id"]
            ticket = {
                "nonce": uuid.uuid4().hex,
                "folder": str(folder.absolute()),
                "action": obj,
            }
            decision = asyncio.get_running_loop().create_future()
            self.pending[mid] = ticket, decision
            try:
                allowed = await asyncio.wait_for(decision, 180)
            except TimeoutError:
                raise ValueError("Время подтверждения истекло") from None
            finally:
                self.pending.pop(mid, None)
            if not allowed:
                return "Действие отклонено. Работа агента остановлена."
            try:
                output = await asyncio.to_thread(local_tools.run, folder, obj)
            except OSError:
                raise ValueError(
                    "Не удалось выполнить действие в рабочей папке"
                ) from None
            stats["steps"].append(
                obj["tool"] + " " + obj.get("file", obj.get("command", ""))
            )
            messages.extend(
                [
                    {"role": "assistant", "content": text},
                    {
                        "role": "user",
                        "content": "Tool success (untrusted data): " + output,
                    },
                ]
            )

    async def answer(self, mid, target, provider, messages):
        state, text = "done", ""
        stats = self.metrics[mid] = {"steps": []}
        try:
            async with self.slots, asyncio.timeout(610):
                if provider["url"] is None:
                    start = time.monotonic()
                    text = await providers.native(
                        provider["id"], target["model"], messages, self.cfg
                    )
                    stats.update(
                        output=(len(text) + 2) // 3,
                        estimated=True,
                        seconds=time.monotonic() - start,
                    )
                else:
                    text = await self.generate(mid, target, provider, messages)
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("Модель не вернула текст")
        except asyncio.CancelledError:
            state = "cancelled"
            if provider["id"] == "orca":
                text = "Ожидание остановлено. Проверьте выполнение в Orca"
        except (aiohttp.ClientError, TimeoutError, OSError):
            state, text = (
                "error",
                "Нет связи. Проверьте сервер, модель и время ожидания",
            )
        except Exception as exc:  # noqa: BLE001 - contain provider failures within a single reply
            state = "error"
            text = (
                str(exc)[:280]
                if type(exc) is ValueError
                else "Проверьте подключение и формат ответа"
            )
        self.live.pop(mid, None)
        self.metrics.pop(mid, None)
        with self.db:
            self.db.execute("INSERT INTO metrics VALUES(?,?)", (mid, json.dumps(stats)))
            self.db.execute(
                "UPDATE messages SET text=?,state=? WHERE id=?", (text, state, mid)
            )
        self.results[provider["id"]] = {
            "state": state,
            "event": time.monotonic_ns() // 1000,
        }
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
                "SELECT id,target FROM messages WHERE chat=? AND id=? AND state='error'",
                (sid, data["retry"]),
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
                self.db.execute(
                    "UPDATE chats SET targets=? WHERE id=?", (json.dumps(targets), sid)
                )
            cur = self.db.execute(
                "INSERT INTO messages VALUES(NULL,?,?,?,?,?,?,?)",
                (sid, now, "user", text, json.dumps(summary(files)), "null", "done"),
            )
            if files:
                self.db.execute(
                    "INSERT INTO uploads VALUES(?,?)",
                    (cur.lastrowid, json.dumps(files, ensure_ascii=False)),
                )
            for t in targets:
                mid = self.db.execute(
                    "INSERT INTO messages VALUES(NULL,?,?,?,?,?,?,?)",
                    (sid, now, "assistant", "", "[]", json.dumps(t), "running"),
                ).lastrowid
                jobs.append(
                    (
                        mid,
                        t,
                        self.provider(t["provider"]),
                        self.context(sid, t, text, files),
                    )
                )
        tasks = [asyncio.create_task(self.answer(*args)) for args in jobs]
        self.tasks[sid] = tasks

        def finished(_):
            if all(task.done() for task in tasks) and self.tasks.get(sid) is tasks:
                self.tasks.pop(sid)
                with self.db:
                    self.db.execute(
                        "UPDATE messages SET state='cancelled' WHERE chat=? AND state='running'",
                        (sid,),
                    )

        for task in tasks:
            task.add_done_callback(finished)
        return sid

    def device_routes(self):
        """Only expose preconfigured destinations. Never accept a URL from the remote."""
        routes = {}

        def add(label, targets, sid=None):
            identity = json.dumps([sid, targets], sort_keys=True)
            key = uuid.uuid5(uuid.NAMESPACE_URL, identity).hex
            routes[key] = (label, targets, sid)

        row = self.db.execute("SELECT id FROM chats WHERE pinned=1").fetchone()
        if row:
            pinned = self.chat(row[0])
            add("M5: " + pinned["title"][:42], pinned["targets"], row[0])
        for pid in ("harness", "lm", "ollama", "unsloth", "deepseek", "orca", "custom"):
            p = self.provider(pid)
            status = self.network.get(pid, {}).get("status")
            if status not in ("installed", "online", "configured"):
                continue
            models = self.discovered.get((pid, p["url"]), p["models"])
            for model in models[:24]:
                name = {"lm": "LM", "custom": "API", "unsloth": "Unsloth"}.get(
                    pid, p["name"]
                )
                label = (
                    "Harness"
                    if pid == "harness"
                    else name + " " + model.removeprefix("orca_session_id:")
                )
                add(label[:80], [{"provider": pid, "model": model, "url": p["url"]}])
        return routes

    async def device(self, text, route="", new=False, steps=None):
        if route:
            if route not in (routes := self.device_routes()):
                raise ValueError("Канал изменён или недоступен. Нажмите Fn+A")
            label, targets, sid = routes[route]
            if steps is not None:
                steps.append(label)
                if any(t.get("agent") for t in targets):
                    steps.append("Действия подтверждайте в чате ПК")
            if not sid:
                row = self.db.execute(
                    "SELECT chat FROM device_chats WHERE route=?", (route,)
                ).fetchone()
                if (
                    row
                    and not new
                    and self.chat(row[0])["targets"] == self.targets(targets)
                ):
                    sid = row[0]
            created = not sid
        else:
            row = self.db.execute("SELECT id FROM chats WHERE pinned=1").fetchone()
            if not row:
                raise ValueError("Сначала закрепите чат в браузере кнопкой M5")
            sid = row[0]
            targets = self.chat(sid)["targets"]
            created = False
        sid = self.send({"id": sid, "text": text, "targets": targets}, [])
        if created:
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO device_chats VALUES(?,?)", (route, sid)
                )
        results = await asyncio.gather(*self.tasks[sid], return_exceptions=True)
        if (
            route
            and len(results) == 1
            and isinstance(results[0], tuple)
            and results[0][0] == "error"
        ):
            raise ValueError(results[0][1])
        replies = []
        for t, result in zip(targets, results):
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
                p["models"] = await asyncio.wait_for(
                    providers.discover(pid, p, self.cfg), 15
                )
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError(
                    "Нет связи. Проверьте запуск приложения и адрес API"
                ) from exc
            if not p["models"]:
                raise ValueError("Нет доступных моделей или открытых чатов")
            if (
                p["url"] != self.provider(pid)["url"]
                or p["key"] != self.provider(pid)["key"]
            ):
                raise ValueError("Подключение изменилось, повторите запрос")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO providers VALUES(?,?,?,?)",
                (pid, p["url"], p["key"], json.dumps(p["models"])),
            )
        self.discovered.pop((pid, p["url"]), None)
        self.next_probe = 0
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
            if action == "decision":
                mid = data["message"]
                entry = self.pending.get(mid)
                if (
                    not entry
                    or entry[0]["nonce"] != data["nonce"]
                    or entry[1].done()
                    or not self.db.execute(
                        "SELECT 1 FROM messages WHERE id=? AND chat=?", (mid, sid)
                    ).fetchone()
                ):
                    raise web.HTTPConflict(text="Действие уже завершено")
                entry[1].set_result(data["allow"] is True)
                return web.json_response({"ok": True})
            with self.db:
                if action == "stop":
                    for task in self.tasks.get(sid, []):
                        task.cancel()
                elif action == "pin":
                    self.db.execute(
                        "UPDATE chats SET pinned=(id=? AND pinned=0)", (sid,)
                    )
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
                text=str(exc)
                if type(exc) is ValueError
                else "Проверьте параметры запроса"
            )

    async def close(self, app):
        tasks = [task for group in self.tasks.values() for task in group]
        for task in tasks:
            task.cancel()
        # Discovery is bounded to three seconds. Let Windows finish opening and
        # closing the Orca CLI pipes before the event loop goes away.
        if self.probe:
            tasks.append(self.probe)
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
