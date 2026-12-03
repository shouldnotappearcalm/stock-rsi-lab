import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts/archive_daban_conversations.py"
spec = importlib.util.spec_from_file_location("archive_daban_conversations", SCRIPT_PATH)
mod = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(mod)


class FakeConversationClient:
    def __init__(self, conversations):
        self._conversations = conversations
        self.archived = []
        self.deleted = []

    def list_conversations(self, include_archived=False):
        return list(self._conversations)

    def archive_conversation(self, convo_id):
        self.archived.append(convo_id)
        return {"id": convo_id}

    def delete_conversation(self, convo_id):
        self.deleted.append(convo_id)
        return {}


class ArchiveDabanConversationsTest(unittest.TestCase):
    def _write_transcript(self, brain_dir: Path, cid: str, records: list[dict]):
        log_dir = brain_dir / cid / ".system_generated/logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "transcript.jsonl").open("w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def test_archive_filters_and_protects_interactive_and_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brain_dir = tmp_path / "brain"
            archive_dir = tmp_path / "logs"

            # 1. Eligible idle cron conversation
            self._write_transcript(
                brain_dir,
                "c-idle-v3",
                [
                    {"type": "USER_INPUT", "content": "你是 A 股打板 v3（B13_BrokenOpenCut）的盘前风控定时任务执行员"},
                    {"type": "PLANNER_RESPONSE", "content": "盘前风控完成，总开关关闭。"},
                ],
            )
            # 2. Interactive cron conversation (>1 user turn) -> must NOT be archived
            self._write_transcript(
                brain_dir,
                "c-interactive",
                [
                    {"type": "USER_INPUT", "content": "你是 A 股打板 v3（B13_BrokenOpenCut）的盘中扫板定时任务执行员"},
                    {"type": "PLANNER_RESPONSE", "content": "OUTSIDE_SCAN_WINDOW"},
                    {"type": "USER_INPUT", "content": "为啥总开关都是关闭的啊"},
                    {"type": "PLANNER_RESPONSE", "content": "因为昨日放量比 0.97 < 1.0。"},
                ],
            )
            # 3. Non-daban normal conversation -> ignored completely
            self._write_transcript(
                brain_dir,
                "c-other",
                [
                    {"type": "USER_INPUT", "content": "帮我看看今天天气"},
                    {"type": "PLANNER_RESPONSE", "content": "晴天"},
                ],
            )

            convos = [
                {
                    "id": "c-idle-v3",
                    "metadata": {"createTime": "2026-12-03T01:26:20Z"},
                    "annotations": {"archived": False, "pinned": False, "starred": False},
                    "state": {"summary": "你是 A 股打板 v3（B13_BrokenOpenCut）的盘前风控定时任务执行员", "runState": "RUN_STATE_IDLE"},
                },
                {
                    "id": "c-interactive",
                    "metadata": {"createTime": "2026-12-03T01:30:33Z"},
                    "annotations": {"archived": False, "pinned": False, "starred": False},
                    "state": {"summary": "你是 A 股打板 v3（B13_BrokenOpenCut）的盘中扫板定时任务执行员", "runState": "RUN_STATE_IDLE"},
                },
                {
                    "id": "c-running",
                    "metadata": {"createTime": "2026-12-03T02:00:00Z"},
                    "annotations": {"archived": False, "pinned": False, "starred": False},
                    "state": {"summary": "你是 A 股打板 3 新策略的盘中扫板定时任务执行员", "runState": "RUN_STATE_RUNNING"},
                },
                {
                    "id": "c-yesterday",
                    "metadata": {"createTime": "2026-12-02T01:26:20Z"},
                    "annotations": {"archived": False, "pinned": False, "starred": False},
                    "state": {"summary": "你是 A 股打板 v3（B13_BrokenOpenCut）的盘前风控定时任务执行员", "runState": "RUN_STATE_IDLE"},
                },
                {
                    "id": "c-other",
                    "metadata": {"createTime": "2026-12-03T02:05:00Z"},
                    "annotations": {"archived": False, "pinned": False, "starred": False},
                    "state": {"summary": "帮我看看今天天气", "runState": "RUN_STATE_IDLE"},
                },
            ]

            client = FakeConversationClient(convos)
            res = mod.run_cleanup(
                client=client,
                target_date="2026-12-03",
                action="archive",
                dry_run=False,
                archive_dir=archive_dir,
                brain_dir=brain_dir,
                current_convo_id="c-self",
            )

            self.assertEqual(res["status"], "OK")
            self.assertEqual(res["total_matched"], 3)
            self.assertEqual(res["cleaned_ids"], ["c-idle-v3"])
            self.assertEqual(set(res["skipped_ids"]), {"c-interactive", "c-running"})
            self.assertEqual(client.archived, ["c-idle-v3"])
            self.assertEqual(client.deleted, [])

            md_path = Path(res["archive_path"])
            self.assertTrue(md_path.exists())
            md_text = md_path.read_text(encoding="utf-8")
            self.assertIn("打板v3-盘前风控", md_text)
            self.assertIn("盘前风控完成，总开关关闭。", md_text)
            self.assertIn("跳过(有人工追问)", md_text)
            self.assertIn("跳过(仍在运行)", md_text)
            self.assertNotIn("c-other", md_text)
            self.assertNotIn("c-yesterday", md_text)

    def test_idempotent_rerun_keeps_already_archived_in_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brain_dir = tmp_path / "brain"
            archive_dir = tmp_path / "logs"

            self._write_transcript(
                brain_dir,
                "c-already",
                [
                    {"type": "USER_INPUT", "content": "你是 A 股打板 v3（B13_BrokenOpenCut）的盘前风控定时任务执行员"},
                    {"type": "PLANNER_RESPONSE", "content": "已归档旧记录"},
                ],
            )
            convos = [
                {
                    "id": "c-already",
                    "metadata": {"createTime": "2026-12-03T01:26:20Z"},
                    "annotations": {"archived": True},
                    "state": {"summary": "你是 A 股打板 v3（B13_BrokenOpenCut）的盘前风控定时任务执行员", "runState": "RUN_STATE_IDLE"},
                },
            ]
            client = FakeConversationClient(convos)
            res = mod.run_cleanup(
                client=client,
                target_date="2026-12-03",
                action="archive",
                dry_run=False,
                archive_dir=archive_dir,
                brain_dir=brain_dir,
            )
            self.assertEqual(res["total_matched"], 1)
            self.assertEqual(res["cleaned_count"], 0)
            self.assertEqual(client.archived, [])
            md_text = Path(res["archive_path"]).read_text(encoding="utf-8")
            self.assertIn("已归档旧记录", md_text)


if __name__ == "__main__":
    unittest.main()
