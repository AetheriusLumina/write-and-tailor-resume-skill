"""Replay synthetic cases with Codex app-server. Runtime users need only SKILL.md."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time

SKILL = Path(__file__).resolve().parents[1]
CASES = json.loads((SKILL / "evals/evals.json").read_text(encoding="utf-8"))["evals"]
INPUTS = {p.relative_to(SKILL): p.read_bytes() for p in
          [SKILL / "SKILL.md", *sorted((SKILL / "references").glob("*.md"))]}
DIGEST = hashlib.sha256(b"".join(path.as_posix().encode() + b"\0" + data + b"\0"
                                 for path, data in INPUTS.items())).hexdigest()


class Server:
    def __init__(self, cwd):
        self.proc = subprocess.Popen(
            ["codex", "app-server", "--stdio"], cwd=cwd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
        )
        self.messages = queue.Queue()
        self.seq = 0
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            for line in self.proc.stdout:
                self.messages.put(json.loads(line))
        finally:
            self.messages.put(None)

    def send(self, message):
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def next(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Codex response timed out")
        try:
            msg = self.messages.get(timeout=remaining)
        except queue.Empty:
            raise TimeoutError("Codex response timed out") from None
        if msg is None:
            raise RuntimeError(f"Codex server exited ({self.proc.poll()})")
        if "method" in msg and "id" in msg:
            # No server-initiated approvals or UI actions in a synthetic test.
            self.send({"id": msg["id"], "error": {"code": -32601, "message": "Unsupported"}})
        return msg

    def rpc(self, method, params):
        self.seq += 1
        self.send({"id": self.seq, "method": method, "params": params})
        deadline = time.monotonic() + 45
        while True:
            msg = self.next(deadline)
            if "method" not in msg and msg.get("id") == self.seq:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg["result"]

    def answer(self, thread, inputs):
        started = self.rpc("turn/start", {"threadId": thread, "input": inputs})
        turn_id = started["turn"]["id"]
        deadline = time.monotonic() + 150
        content = []
        while True:
            msg = self.next(deadline)
            p = msg.get("params", {})
            if p.get("threadId") != thread:
                continue
            if msg.get("method") == "item/completed" and p.get("turnId") == turn_id:
                item = p["item"]
                if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                    content.append(item["text"])
            if msg.get("method") == "turn/completed" and p["turn"]["id"] == turn_id:
                turn = p["turn"]
                if turn["status"] != "completed" or not content:
                    raise RuntimeError(str(turn.get("error") or turn["status"]))
                return "\n\n".join(content)

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def run(case, mode, output):
    # The temporary child is created and removed under this project only.
    with tempfile.TemporaryDirectory(prefix=".resume-eval-", dir=SKILL.parent) as tmp:
        root = Path(tmp)
        subprocess.run(["git", "init", "-q", tmp], check=True)
        if mode in ("native", "discover", "file"):
            dest = root / SKILL.name if mode == "file" else root / ".agents" / "skills" / SKILL.name
            dest.mkdir(parents=True)
            for path, data in INPUTS.items():
                (dest / path).parent.mkdir(parents=True, exist_ok=True)
                (dest / path).write_bytes(data)
        server = Server(SKILL.parent)
        try:
            server.rpc("initialize", {"clientInfo": {"name": "resume-eval", "version": "1"}})
            server.send({"method": "initialized", "params": {}})
            skill_input = None
            if mode in ("native", "discover"):
                listing = server.rpc("skills/list", {"cwds": [tmp], "forceReload": True})
                matches = [s for group in listing["data"] for s in group["skills"]
                           if s["name"] == SKILL.name and s["enabled"]
                           and Path(s["path"]).resolve() == (dest / "SKILL.md").resolve()]
                if len(matches) != 1:
                    raise RuntimeError("Project skill was not discovered exactly once")
                found = matches[0]
                print(f"Discovered {found['name']} (scope={found['scope']}, enabled=true)", flush=True)
                skill_input = {"type": "skill", "name": found["name"], "path": found["path"]}
            if mode == "discover":
                return
            params = {"cwd": tmp, "sandbox": "read-only", "ephemeral": True, "approvalPolicy": "never",
                      "developerInstructions": "按求职者实际请求直接作答。只使用本次输入及明确提供的技能，不读其他技能、个人资料或联网；各轮用户可见的答复放在最终消息中。"}
            thread = server.rpc("thread/start", params)["thread"]["id"]
            exchange = []
            for index, user in enumerate([case["prompt"], *case["followups"]]):
                message = user
                if mode == "paste" and index == 0:
                    message = INPUTS[Path("SKILL.md")].decode("utf-8") + "\n\n用户：\n" + user
                if mode == "file" and index == 0:
                    message = "读取本工作区 write-and-tailor-resume/SKILL.md 并按需读取其中的参考文件，按照该技能响应。\n用户：" + user
                if mode == "documents" and index == 0:
                    documents = "\n\n".join(f"【文件 {path.as_posix()}】\n" + data.decode("utf-8")
                                             for path, data in INPUTS.items())
                    message = "请按以下技能入口和配套知识文件处理求职者的问题。\n" + documents + "\n\n用户：" + user
                inputs = [{"type": "text", "text": message}]
                if index == 0:
                    inputs.extend({"type": "localImage", "path": str(SKILL / "evals" / image)}
                                  for image in case.get("images", []))
                if index == 0 and skill_input:
                    inputs.append(skill_input)
                reply = server.answer(thread, inputs)
                exchange.append({"user": user, "assistant": reply})
                output.write_text(json.dumps({"case": case["id"], "mode": mode,
                                             "skill_sha256": None if mode == "control" else DIGEST,
                                             "turns": exchange},
                                             ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(f"{mode} {case['id']} turn {index + 1} recorded", flush=True)
        finally:
            server.close()


def run_release(directory):
    directory.mkdir(parents=True, exist_ok=False)
    modes = {"D": "documents", "E": "documents", "M": "paste", "J": "paste"}
    jobs = [(case, modes.get(case["id"], "native")) for case in CASES]
    jobs.sort(key=lambda job: job[0]["id"] not in ("V", "W", "X"))
    jobs.append((CASES[0], "control"))
    failed = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(run, case, mode, directory / f"{case['id']}-{mode}.json"):
                   f"{case['id']}-{mode}" for case, mode in jobs}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                failed.append(futures[future])
                print(f"{futures[future]}: {exc}", flush=True)
    if failed:
        raise SystemExit("Incomplete runs: " + ", ".join(failed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["discover", "native", "file", "documents", "paste", "control", "release"])
    parser.add_argument("--case", choices=[c["id"] for c in CASES], default="A")
    parser.add_argument("--output", type=Path, help="new transcript file or new directory for release")
    args = parser.parse_args()
    if args.mode != "discover" and (not args.output or args.output.exists()):
        parser.error("Supply a new --output file for this run")
    if args.mode == "release":
        run_release(args.output)
    else:
        run(next(c for c in CASES if c["id"] == args.case), args.mode, args.output)
