"""Verify captured turns, runtime fingerprint, local links, and optional source archive."""
import argparse
import hashlib
import json
from pathlib import Path
import re
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
SUITE = json.loads((ROOT / "evals/evals.json").read_text(encoding="utf-8"))["evals"]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify():
    files = [ROOT / "SKILL.md", *sorted((ROOT / "references").glob("*.md"))]
    fingerprint = hashlib.sha256(b"".join(
        p.relative_to(ROOT).as_posix().encode() + b"\0" + p.read_bytes() + b"\0"
        for p in files)).hexdigest()
    entry = files[0].read_text(encoding="utf-8")
    require(entry.startswith(f"---\nname: {ROOT.name}\ndescription: "), "Skill name mismatch")
    for md in ROOT.rglob("*.md"):
        for link in re.findall(r"\]\(([^)\n]+)\)", md.read_text(encoding="utf-8")):
            if link.startswith(("https://", "http://", "#")):
                continue
            require((md.parent / link.split("#")[0]).exists(), f"Broken link: {md.name}: {link}")
    final = ROOT / "evals/records"
    expected = {}
    modes = {"D": "documents", "E": "documents", "J": "paste", "M": "paste"}
    for case in SUITE:
        expected[(case["id"], modes.get(case["id"], "native"))] = case
        for image in case.get("images", []):
            require((ROOT / "evals" / image).is_file(), f"Missing fixture: {image}")
    expected[("A", "control")] = next(case for case in SUITE if case["id"] == "A")
    seen, replies, greetings = set(), 0, 0
    first_use = set("ABCDEFMNOPQTU") | {"AA"}
    for path in sorted(final.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        key = data["case"], data["mode"]
        require(key in expected and key not in seen, f"Unexpected or duplicate run: {key}")
        seen.add(key)
        case = expected[key]
        require([turn["user"] for turn in data["turns"]] == [case["prompt"], *case["followups"]],
                f"Incomplete input sequence: {key}")
        require(all(turn["assistant"].strip() for turn in data["turns"]), f"Empty reply: {key}")
        if key[1] == "control":
            require(data["skill_sha256"] is None, "Control unexpectedly used Skill fingerprint")
            continue
        require(data["skill_sha256"] == fingerprint, f"Source changed since run: {key}")
        if key[0] == "AA":
            for t in data["turns"][:2]:
                require(re.search(r"进度[^\n]{0,12}\[>\]", t["assistant"]), "Role was marked established too soon")
            mapped = data["turns"][2]["assistant"]
            require(all(term in mapped for term in ("损耗", "异常", "偶尔")), "Role evidence or occasional duty lost")
        if key[0] in first_use:
            opening = data["turns"][0]["assistant"].strip()
            first_paragraph = opening.split("\n\n", 1)[0]
            require("悠悠老师" in first_paragraph and "指导" in first_paragraph
                    and any(word in first_paragraph for word in ("全程", "整个", "整项")),
                    f"Project-wide credit missing: {key}")
            require("你会了就是你的" in re.sub(r"[，,\s]", "", first_paragraph)
                    and all(word in first_paragraph for word in ("吹", "背景", "身份")),
                    f"Teacher's two opening principles missing: {key}")
            require("加法" in opening and "减法" in opening, f"First-use philosophy missing: {key}")
            require("→" in opening and all(word in opening for word in ("定位", "规划", "母稿")),
                    f"First-use roadmap missing: {key}")
            require(all(step in opening for step in ("岗位定位", "流程规划", "经历加法", "简历减法", "留存版本")) and all(opening.count(n) >= 2 for n in "①②③④⑤"),
                    f"A stage is missing from the roadmap or hands-on examples: {key}")
            greetings += 1
        for i, turn in enumerate(data["turns"], 1):
            require(re.search(r"进度[^\n]{0,12}(?:\[[x> ]\]\s*){5}(?!\s*\[[x> ]\])", turn["assistant"]),
                    f"Five-slot progress missing: {key} turn {i}")
        replies += len(data["turns"])
    require(seen == set(expected), f"Missing runs: {set(expected) - seen}")
    print(f"{len(SUITE)} Skill cases; {replies} actual replies; {greetings} first-use openings; "
          f"one five-turn control; runtime SHA-256 {fingerprint}")


def verify_zip(path):
    with ZipFile(path) as archive:
        expected = {p.relative_to(ROOT.parent).as_posix(): p for p in ROOT.rglob("*")
                    if p.is_file() and not any(part in (".git", "__pycache__")
                                               for part in p.relative_to(ROOT).parts)}
        require(archive.testzip() is None, "ZIP CRC check failed")
        require(len(archive.namelist()) == len(expected) and set(archive.namelist()) == set(expected),
                "ZIP file list differs from source")
        for name, p in expected.items():
            require(archive.read(name) == p.read_bytes(), f"ZIP content mismatch: {name}")
        print(f"{len(expected)} source and ZIP entries identical")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path)
    args = parser.parse_args()
    verify()
    if args.zip:
        verify_zip(args.zip)
