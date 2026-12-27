#!/usr/bin/env python3
"""Подмена `opencode` в PATH для сквозного теста фабрики (FAC-010).

FAKE_OC_DIR — каталог теста (промпты и счётчик вызовов), FAKE_OC_SCENARIO —
`success` или `401`. Поток — фикстуры, снятые с настоящего OpenCode.
"""
import json
import os
import pathlib
import sys

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "opencode"
MUL = "\n\ndef mul(a, b):\n    return a * b\n"
TEST = ("\n\nclass TestMul(unittest.TestCase):\n    def test_mul(self):\n"
        "        self.assertEqual(calc.mul(3, 4), 12)\n")


def main() -> int:
    if sys.argv[1:] == ["--version"]:
        print("1.16.2")
        return 0
    out = pathlib.Path(os.environ["FAKE_OC_DIR"])
    call = len(list(out.glob("prompt-*.txt"))) + 1
    (out / f"prompt-{call}.txt").write_text(sys.stdin.read(), encoding="utf-8")
    if os.environ.get("FAKE_OC_SCENARIO") == "401":
        sys.stdout.write((FIXTURES / "error-401.jsonl").read_text("utf-8"))
        return 0
    repo = pathlib.Path(sys.argv[sys.argv.index("--dir") + 1])
    # Первый раунд — без теста: за это ревьюер и вернёт работу.
    name, extra = ("calc.py", MUL) if call == 1 else ("test_calc.py", TEST)
    with (repo / name).open("a", encoding="utf-8") as f:
        f.write(extra)
    report = {"status": "done", "summary": "mul добавлен", "acceptance": [
        {"id": "A1", "status": "met"}, {"id": "A2", "status": "met"}]}
    for line in (FIXTURES / "success.jsonl").read_text("utf-8").splitlines():
        event = json.loads(line)
        if event["type"] == "text":
            event["part"]["text"] = f"```json\n{json.dumps(report)}\n```"
        print(json.dumps(event))
    return 0


if __name__ == "__main__":
    sys.exit(main())
