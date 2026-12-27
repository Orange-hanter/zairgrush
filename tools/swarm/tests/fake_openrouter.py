"""Фейковый OpenRouter на 127.0.0.1: очередь ответов и запись запросов.

Общий для тестов FAC-002, FAC-008 и FAC-010. Ответ в очереди — dict
(тело с кодом 200) или кортеж (код, тело, заголовки[, пауза]): тело bytes
уходит как есть, пауза — секунд перед каждым байтом. Пустая очередь —
код 500, чтобы лишний запрос не прошёл незамеченным. GET (/key) берёт из
своей очереди `keys`; пути GET пишутся в `gets`.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def reply(*calls, content=None, cost=0.01, **message):
    """Ответ модели. calls — пары (имя инструмента, аргументы)."""
    msg = {"role": "assistant", "content": content, **message}
    if calls:
        msg["tool_calls"] = [
            {"id": f"call-{i}-{name}", "type": "function",
             "function": {"name": name,
                          "arguments": args if isinstance(args, str)
                          else json.dumps(args, ensure_ascii=False)}}
            for i, (name, args) in enumerate(calls)]
    usage = {"prompt_tokens": 100, "completion_tokens": 10,
             "prompt_tokens_details": {"cached_tokens": 40}}
    if cost is not None:
        usage["cost"] = cost
    return {"choices": [{"message": msg}], "usage": usage}


class FakeOpenRouter:
    def __init__(self, *queue):
        self.queue = list(queue)
        self.bodies = []
        self.headers = []
        self.keys = []
        self.gets = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                fake.bodies.append(json.loads(self.rfile.read(length)))
                fake.headers.append(dict(self.headers))
                self.answer(fake.queue)

            def do_GET(self):
                fake.gets.append(self.path)
                fake.headers.append(dict(self.headers))
                self.answer(fake.keys)

            def answer(self, queue):
                item = queue.pop(0) if queue else (
                    500, {"error": {"message": "очередь пуста"}}, {})
                status, body, headers, *pause = (
                    item if isinstance(item, tuple) else (200, item, {}))
                data = (body if isinstance(body, bytes)
                        else json.dumps(body).encode())
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if not pause:
                    self.wfile.write(data)
                    return
                try:
                    for i in range(len(data)):
                        time.sleep(pause[0])
                        self.wfile.write(data[i:i + 1])
                except OSError:
                    pass  # клиент ушёл по своему таймауту

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
