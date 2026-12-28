"""手动诊断本机 Codex 对话，可选 Dubias 独立抽检。"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
HISTORY = ROOT / "history"
DUBIAS = ROOT / "node_modules" / "lmfpd"
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def choose_thread():
    db = max(HOME.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, default=None)
    if not db:
        raise ValueError("找不到本机 Codex 会话索引")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        rows = conn.execute("""
            SELECT id, updated_at, title, rollout_path, model_provider FROM threads
            WHERE archived=0 AND thread_source='user' AND agent_role IS NULL
              AND attached_thread_parent_id IS NULL
            ORDER BY updated_at DESC
        """).fetchall()
    if not rows:
        raise ValueError("没有可选对话")
    for i, (_, updated, title, _, _) in enumerate(rows, 1):
        label = " ".join((title or "未命名").split())[:50]
        print(f"{i:3}  {datetime.fromtimestamp(updated):%m-%d %H:%M}  {label}")
    choice = input("选择对话序号（回车退出）> ").strip()
    if not choice:
        return None
    if not choice.isdecimal() or not 1 <= int(choice) <= len(rows):
        raise ValueError("对话序号无效")
    return rows[int(choice) - 1]


def read_log(path, thread):
    turns = {}
    current = None
    compactions = 0
    seen = set()
    owner = None
    with path.open("rb") as stream:
        # 固定读取边界，跳过写入中的最后一行。
        remaining = os.fstat(stream.fileno()).st_size
        while remaining:
            line = stream.readline(remaining)
            if not line.endswith(b"\n"):
                break
            remaining -= len(line)
            event = json.loads(line)
            p = event["payload"]
            kind = event["type"]
            if kind == "session_meta":
                owner = p["id"]
            elif kind == "compacted":
                compactions += 1
                if current:
                    current.pop("context_ratio", None)
            elif kind == "turn_context":
                current = turns.setdefault(p["turn_id"], {"status": "running"})
                current.update(model=p.get("model"), effort=p.get("effort"))
            elif kind == "token_usage_record":
                row = turns.get(p.get("turn_id"))
                if row is None or p.get("thread_id", thread) != thread:
                    continue
                rid = p.get("response_id")
                if rid and rid in seen:
                    continue
                seen.add(rid)
                if p.get("model"):
                    row["usage_model"] = p["model"]
                for key in ("output_tokens", "reasoning_output_tokens"):
                    value = (p.get("usage") or {}).get(key)
                    if value is not None:
                        row[key] = row.get(key, 0) + value
            elif kind == "event_msg":
                action = p.get("type")
                if action == "task_started":
                    current = None
                elif action == "token_count" and current:
                    info = p.get("info") or {}
                    limit = info.get("model_context_window")
                    used = (info.get("last_token_usage") or {}).get("total_tokens")
                    if limit and used is not None:
                        current["context_ratio"] = used / limit
                elif action in ("task_complete", "turn_aborted"):
                    row = turns.get(p.get("turn_id"))
                    if row:
                        row["status"] = action
                        duration = p.get("duration_ms")
                        if duration and "output_tokens" in row:
                            row["turn_tokens_per_second"] = row["output_tokens"] * 1000 / duration
                        row["first_token_ms"] = p.get("time_to_first_token_ms")
    if owner != thread or not turns:
        raise ValueError("缺少可核对的对话记录，请等待日志写入")
    for row in turns.values():
        if row.get("output_tokens") and "reasoning_output_tokens" in row:
            row["reasoning_ratio"] = row["reasoning_output_tokens"] / row["output_tokens"]
    return list(turns.values()), compactions


def find_codex():
    codex = shutil.which("codex.exe")
    if codex:
        return codex
    # 普通终端通常只有 npm 入口，桌面版的原生 CLI 存在版本子目录中。
    local = os.environ.get("LOCALAPPDATA")
    if local:
        folder = Path(local) / "OpenAI" / "Codex" / "bin"
        latest = max(folder.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime, default=None)
        if latest:
            return str(latest)
    shim = shutil.which("codex.cmd")
    if shim:
        package = Path(shim).parent / "node_modules/@openai/codex/node_modules/@openai"
        native = next(package.glob("codex-win32-*/vendor/*/bin/codex.exe"), None)
        if native:
            return str(native)
    raise ValueError("找不到原生 codex.exe，请将其所在目录加入 PATH")


def fingerprint(model, effort, timeout):
    node = shutil.which("node")
    if not node:
        raise ValueError("找不到 node，请安装 Node.js 22 或更高版本并加入 PATH")
    if not all((DUBIAS / name).is_file() for name in ("bin/fpd.js", "data/unified_bank.json")):
        raise ValueError("Dubias 文件缺失，请在项目目录运行 npm ci --ignore-scripts")
    codex = find_codex()
    bank = json.loads((DUBIAS / "data/unified_bank.json").read_text(encoding="utf-8"))
    if model not in {m["id"] for m in bank["models"]} or effort not in EFFORTS:
        raise ValueError("指纹库缺少该模型或推理档位未知")
    command = [node, str(DUBIAS / "bin/fpd.js"), "--codex-cli-path", codex,
               "--model", model, "--effort", effort, "--count", "3", "--retries", "0",
               "--timeout", str(timeout), "--json", "--no-update-check"]
    proc = subprocess.run(command, cwd=ROOT, capture_output=True, stdin=subprocess.DEVNULL)
    if not proc.stdout.strip():
        raise ValueError("Dubias 抽检失败，请检查 CLI 登录、模型访问权限和网络")
    report = json.loads(proc.stdout)
    # 全部失败时 Dubias 也会输出各组诊断，不能只看退出码。
    samples = [sample_summary(s) for s in report["rounds"][0]["samples"]]
    try:
        if proc.returncode:
            raise ValueError("Dubias 抽检未成功")
        result = parse_result(report)
    except ValueError as exc:
        result = {"error": str(exc)}
    result["samples"] = samples
    result["timeout_seconds"] = timeout
    result["bank_built_at"] = bank["built_at"]
    return result


def sample_summary(sample):
    # 原始错误可能含账号和路径，历史只保留分类及计数。
    error = sample.get("error", "").lower()
    reason = None
    if sample["state"] not in ("complete", "truncated"):
        reason = "请求失败"
        for marker, label in (
            ("timed out", "超时"), ("too few valid numbers", "数字不足"),
            ("model_not_found", "模型不可用"), ("rate_limit", "限流"),
            ("unexpected codex cli item", "出现额外操作"),
            ("enoent", "找不到程序"), ("no final agent message", "缺少最终回答"),
        ):
            if marker in error:
                reason = label
                break
    return dict(state=sample["state"], reason=reason, expected=sample["expectedCount"],
                count=sample["count"], duration_ms=sample["finishedAt"] - sample["startedAt"])


def parse_result(report):
    a = report["rounds"][0].get("analysis")
    if not a or not a.get("results") or a.get("decision") == "not_model":
        raise ValueError("Dubias 未取得有效排名")
    # Dubias 的完整校准报告可省略 decision，部分样本仍不展示置信度。
    calibrated = (a["used_outputs"] == 3 and a.get("probability_status") == "reference_calibrated"
                  and a.get("decision") != "partial")
    top = a["results"][:5]
    return dict(prediction=top[0]["model"], used_outputs=a["used_outputs"],
                confidence=top[0]["probability"] if calibrated else None,
                top_candidates=top)


def diagnose(turns, compactions, probe):
    latest = turns[-1]
    model = latest["model"]
    note = "最新轮仍在进行。" if latest["status"] == "running" else ""
    failures = "、".join(dict.fromkeys(s["reason"] for s in probe.get("samples", []) if s["reason"]))
    if probe.get("error"):
        return f"指纹抽检未完成，暂时无法判断是否降级。{failures or probe['error']}。"
    elif probe:
        if probe["used_outputs"] < 3:
            detail = f"（{failures}）" if failures else ""
            note += f"抽检仅 {probe['used_outputs']}/3 组有效{detail}，无法给出可靠置信度。"
        elif (probe["confidence"] or 0) < 0.95:
            note += "抽检证据不足。"
        elif probe["prediction"] != model:
            return (note + f"独立抽检提示路由可能异常，{model} 的样本更接近 {probe['prediction']}。"
                    "建议稍后复测，原对话的实际模型仍待确认。")
        else:
            note += f"独立抽检与 {model} 一致。"
    if not model:
        return note + "日志缺少模型信息，暂时无法判断。"
    if latest.get("usage_model", model) != model:
        return note + "本轮用量记录与所选模型不一致，建议核对模型设置。"
    if len(turns) > 1:
        prev = turns[-2]
        if prev["model"] and prev["model"] != model:
            return note + f"最近两轮记录的模型从 {prev['model']} 变为 {model}，建议核对选择。"
        if (prev["effort"] in EFFORTS and latest["effort"] in EFFORTS
                and EFFORTS.index(prev["effort"]) > EFFORTS.index(latest["effort"])):
            return note + "最近一轮推理档位调低，建议核对推理设置。"
    if latest.get("context_ratio", 0) >= 0.9:
        return note + "上下文接近上限，若已遗漏要求，建议整理任务后换新对话。"
    if "context_ratio" not in latest or not latest.get("usage_model"):
        return note + "本轮用量记录尚不完整，暂时无法判断。"
    if compactions and probe and (probe.get("confidence") or 0) < 0.95:
        return note + "暂无法判断是否降智。对话有压缩记录，若出现遗忘，建议重申关键要求。"
    if compactions:
        return note + "对话经历过上下文压缩，若出现遗忘，建议重申关键要求。现有证据不足以判断降智。"
    if probe and (probe.get("confidence") or 0) < 0.95:
        return note + "日志未见明显异常，模型路由待复测。"
    return note + "日志暂未显示明显异常，可继续使用。实际解题能力仍需结合任务表现判断。"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, default=240, help="每组抽检超时秒数，默认 240")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("超时必须为正数")
    selected = choose_thread()
    if not selected:
        return 0
    thread, _, _, path, provider = selected
    turns, compactions = read_log(Path(path), thread)
    latest = turns[-1]
    model, effort = latest["model"], latest["effort"]
    probe = {}
    prompt = f"用当前 CLI 配置按 {model} / {effort} 独立抽检？预计 3 次请求 [y/N] "
    if input(prompt).strip().lower() in ("y", "yes"):
        try:
            probe = fingerprint(model, effort, args.timeout)
        except (OSError, KeyError, IndexError, TypeError, ValueError) as exc:
            probe = {"error": str(exc) if type(exc) is ValueError else "抽检执行或报告解析失败"}
    conclusion = diagnose(turns, compactions, probe)
    now = datetime.now(timezone.utc)
    report = HISTORY / "runs" / now.strftime("%Y%m%dT%H%M%S%fZ.json")
    summary = dict(checked_at=now.isoformat(), thread_id=thread, requested_model=model,
                   reasoning=effort, provider=provider, report=str(report.relative_to(ROOT)),
                   conclusion=conclusion, probe_requested=bool(probe), **probe)
    report.parent.mkdir(parents=True, exist_ok=True)
    with report.open("x", encoding="utf-8") as stream:
        json.dump(dict(summary, turns=turns, compactions=compactions), stream, ensure_ascii=False, indent=2)
    with (HISTORY / "history.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(summary, ensure_ascii=False) + "\n")
    print("综合判断　" + conclusion)
    return int("error" in probe)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except (EOFError, KeyboardInterrupt):
        sys.exit(130)
    except (OSError, sqlite3.Error, KeyError, ValueError) as exc:
        sys.exit(str(exc) if type(exc) is ValueError else "读取会话或保存报告失败，请检查日志格式与目录权限。")
