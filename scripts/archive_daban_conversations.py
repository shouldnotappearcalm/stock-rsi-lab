#!/usr/bin/env python3
"""Archive daily A-share Daban scheduled-task conversations into a Markdown log
and archive (or delete) the processed Antigravity conversations.

Usage:
  python3 scripts/archive_daban_conversations.py [--date YYYY-MM-DD] [--action archive|delete] [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

TZ8 = datetime.timezone(datetime.timedelta(hours=8))
REPO_ROOT = Path("/Users/calm/dev/git_repo/stock-rsi-lab")
DEFAULT_ARCHIVE_DIR = REPO_ROOT / "data/local/paper-daban-logs"
DEFAULT_BRAIN_DIR = Path.home() / ".gemini/antigravity/brain"

DABAN_PROMPT_PREFIXES = (
    "你是 A 股打板 v3",
    "你是 A 股打板 3 新策略",
)


def parse_rfc3339(ts: str | None) -> datetime.datetime | None:
    if not ts:
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(TZ8)


def classify_daban_task(text: str) -> str | None:
    if not text:
        return None
    is_v3 = "你是 A 股打板 v3" in text
    is_new3 = "你是 A 股打板 3 新策略" in text
    if not (is_v3 or is_new3):
        return None
    group = "打板v3" if is_v3 else "打板3新策略"
    if "盘前风控" in text:
        phase = "盘前风控"
    elif "盘中扫板" in text:
        phase = "盘中扫板"
    elif "收盘结算" in text:
        phase = "收盘结算"
    else:
        phase = "定时任务"
    return f"{group}-{phase}"


def read_transcript_summary(convo_id: str, brain_dir: Path = DEFAULT_BRAIN_DIR) -> dict[str, Any]:
    tpath = brain_dir / convo_id / ".system_generated/logs/transcript.jsonl"
    result: dict[str, Any] = {
        "exists": tpath.exists(),
        "user_turns": 0,
        "first_user_text": "",
        "final_reply": "",
    }
    if not tpath.exists():
        return result

    with tpath.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            rtype = rec.get("type")
            if rtype == "USER_INPUT":
                result["user_turns"] += 1
                if result["user_turns"] == 1:
                    result["first_user_text"] = str(rec.get("content") or "")
            elif rtype == "PLANNER_RESPONSE":
                content = str(rec.get("content") or "").strip()
                if content:
                    result["final_reply"] = content
    return result


class ConversationClient:
    def __init__(self, ls_address: str, csrf_token: str) -> None:
        if not ls_address or not csrf_token:
            raise RuntimeError(
                "Missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN environment variable."
            )
        self.base_url = f"http://{ls_address}/product.v1.ConversationService"
        self.csrf_token = csrf_token

    def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/{method}"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=15) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{method} HTTP {exc.code}: {err_body}") from exc

    def list_conversations(self, include_archived: bool = False) -> list[dict[str, Any]]:
        all_convos: list[dict[str, Any]] = []
        page_token = ""
        while True:
            payload: dict[str, Any] = {"pageSize": 100, "includeArchived": include_archived}
            if page_token:
                payload["pageToken"] = page_token
            res = self._post("ListConversations", payload)
            all_convos.extend(res.get("conversations") or [])
            page_token = res.get("nextPageToken") or ""
            if not page_token:
                break
        return all_convos

    def archive_conversation(self, convo_id: str) -> dict[str, Any]:
        return self._post(
            "UpdateConversation",
            {"conversationId": convo_id, "annotations": {"archived": True}},
        )

    def delete_conversation(self, convo_id: str) -> dict[str, Any]:
        return self._post("DeleteConversation", {"conversationId": convo_id})


def extract_status_tag(final_reply: str) -> str:
    if not final_reply:
        return "无回复"
    if "OUTSIDE_SCAN_WINDOW" in final_reply:
        return "窗外跳过"
    if "REGIME_OFF_SKIP" in final_reply:
        return "总开关关闭跳过"
    if "NON_TRADING_DAY" in final_reply:
        return "非交易日跳过"
    if "ERROR" in final_reply or "异常" in final_reply or "失败" in final_reply:
        return "异常/需关注"
    return "正常完成"


def render_archive_markdown(target_date: str, entries: list[dict[str, Any]], generated_at: str) -> str:
    lines = [
        f"# A 股打板模拟盘定时任务过程归档 ({target_date})",
        "",
        f"- 归档生成时间：`{generated_at}`",
        f"- 归档会话总数：`{len(entries)}`",
        "",
        "## 执行总览",
        "",
        "| 时间 (CST) | 任务类型 | 状态 | 处理动作 | 会话 ID |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for e in entries:
        lines.append(
            f"| `{e['time_cst']}` | {e['task_type']} | {e['status_tag']} | {e['disposition']} | [`{e['id'][:8]}`](conversation://{e['id']}) |"
        )

    lines.extend(["", "## 详细执行记录", ""])
    for e in entries:
        lines.append(f"### {e['time_cst']} · {e['task_type']} (`{e['id'][:8]}`)")
        lines.append(f"- 会话链接：[{e['id']}](conversation://{e['id']})")
        lines.append(f"- 运行状态：`{e['run_state']}` ｜ 用户轮次：`{e['user_turns']}` ｜ 处理动作：`{e['disposition']}`")
        lines.append("")
        reply = e["final_reply"].strip() if e["final_reply"] else "_（未提取到最终回复）_"
        lines.append(reply)
        lines.append("")
        lines.append("---")
        lines.append("")

    return "\n".join(lines)


def run_cleanup(
    client: Any,
    target_date: str,
    action: str = "archive",
    dry_run: bool = False,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    brain_dir: Path = DEFAULT_BRAIN_DIR,
    current_convo_id: str | None = None,
) -> dict[str, Any]:
    convos = client.list_conversations(include_archived=True)
    matched: list[dict[str, Any]] = []

    for c in convos:
        cid = str(c.get("id") or "")
        if not cid or cid == current_convo_id:
            continue
        meta = c.get("metadata") or {}
        ann = c.get("annotations") or {}
        st = c.get("state") or {}

        create_dt = parse_rfc3339(meta.get("createTime"))
        if create_dt is None or create_dt.strftime("%Y-%m-%d") != target_date:
            continue

        summary = str(st.get("summary") or "")
        task_type = classify_daban_task(summary)
        transcript = None
        if task_type is None:
            transcript = read_transcript_summary(cid, brain_dir=brain_dir)
            task_type = classify_daban_task(transcript["first_user_text"])
        if task_type is None:
            continue

        if transcript is None:
            transcript = read_transcript_summary(cid, brain_dir=brain_dir)

        run_state = str(st.get("runState") or "UNKNOWN")
        pinned = bool(ann.get("pinned"))
        starred = bool(ann.get("starred"))
        already_archived = bool(ann.get("archived"))
        user_turns = transcript["user_turns"]
        final_reply = transcript["final_reply"]

        if already_archived and action == "archive":
            disposition = "已归档(幂等保留)"
            eligible = False
        elif run_state != "RUN_STATE_IDLE":
            disposition = "跳过(仍在运行)"
            eligible = False
        elif pinned or starred:
            disposition = "跳过(已置顶/星标)"
            eligible = False
        elif user_turns > 1:
            disposition = "跳过(有人工追问)"
            eligible = False
        else:
            disposition = f"{'模拟' if dry_run else ''}{'归档(archive)' if action == 'archive' else '删除(delete)'}"
            eligible = True

        matched.append(
            {
                "id": cid,
                "create_dt": create_dt,
                "time_cst": create_dt.strftime("%H:%M:%S"),
                "task_type": task_type,
                "run_state": run_state,
                "user_turns": user_turns,
                "final_reply": final_reply,
                "status_tag": extract_status_tag(final_reply),
                "disposition": disposition,
                "eligible": eligible,
            }
        )

    matched.sort(key=lambda x: (x["create_dt"], x["id"]))
    now_str = datetime.datetime.now(TZ8).strftime("%Y-%m-%d %H:%M:%S CST")

    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / f"{target_date}-cron-archive.md"

    if matched and not dry_run:
        md = render_archive_markdown(target_date, matched, now_str)
        tmp_path = archive_path.with_suffix(".md.tmp")
        tmp_path.write_text(md, encoding="utf-8")
        os.replace(tmp_path, archive_path)

    cleaned_ids: list[str] = []
    skipped_ids: list[str] = []
    errors: list[dict[str, str]] = []

    for e in matched:
        if not e["eligible"]:
            skipped_ids.append(e["id"])
            continue
        if dry_run:
            cleaned_ids.append(e["id"])
            continue
        try:
            if action == "delete":
                client.delete_conversation(e["id"])
            else:
                client.archive_conversation(e["id"])
            cleaned_ids.append(e["id"])
        except Exception as exc:
            errors.append({"id": e["id"], "error": str(exc)})

    return {
        "status": "OK" if not errors else "PARTIAL_ERROR",
        "date": target_date,
        "action": action,
        "dry_run": dry_run,
        "archive_path": str(archive_path) if matched else None,
        "total_matched": len(matched),
        "cleaned_count": len(cleaned_ids),
        "skipped_count": len(skipped_ids),
        "cleaned_ids": cleaned_ids,
        "skipped_ids": skipped_ids,
        "errors": errors,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Archive and clean up daily Daban cron conversations.")
    parser.add_argument(
        "--date",
        default=datetime.datetime.now(TZ8).strftime("%Y-%m-%d"),
        help="Target date in YYYY-MM-DD (Asia/Shanghai). Defaults to today.",
    )
    parser.add_argument(
        "--action",
        choices=("archive", "delete"),
        default="archive",
        help="Whether to archive (default, reversible) or permanently delete cleaned conversations.",
    )
    parser.add_argument("--archive-dir", default=str(DEFAULT_ARCHIVE_DIR))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    client = ConversationClient(
        ls_address=os.environ.get("ANTIGRAVITY_LS_ADDRESS", ""),
        csrf_token=os.environ.get("ANTIGRAVITY_CSRF_TOKEN", ""),
    )
    res = run_cleanup(
        client=client,
        target_date=args.date,
        action=args.action,
        dry_run=args.dry_run,
        archive_dir=Path(args.archive_dir),
        current_convo_id=os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res["errors"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
