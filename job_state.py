import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4


def account_tag(key):
    # 只存不可反向读取的标识，防止换 Key 后用新 Key 查询旧任务。
    return hashlib.sha256(key.encode()).hexdigest()


class JobSlots:
    """保留尚未确认终态的远端任务名额，避免本地超时或重载挤满 PixAI 队列。"""

    LIMIT = 10

    def __init__(self, path: Path):
        self.path = path
        try:
            self.entries = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            self.entries = {}
        if not isinstance(self.entries, dict) or any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("account"), str)
            or (entry.get("task") is not None and not isinstance(entry["task"], str))
            for entry in self.entries.values()
        ):
            raise ValueError("invalid slot storage")

    def change(self, token, entry):
        entries = dict(self.entries)
        if entry is None:
            entries.pop(token, None)
        else:
            entries[token] = entry
        temporary = self.path.with_suffix(".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as output:
                json.dump(entries, output)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)
        self.entries = entries

    def reserve(self, key):
        if len(self.entries) >= self.LIMIT:
            return None
        token = uuid4().hex[:12]
        self.change(token, {"account": account_tag(key), "task": None})
        return token

    def attach(self, token, task_id):
        self.change(token, {**self.entries[token], "task": task_id})
