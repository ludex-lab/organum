"""벤더 어댑터 — Codex 파서/발견 + snapshot 정규화 (실물 v0.144.1 스키마 기반 fixture)."""

import datetime
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from organum import adapters


def _codex_rollout(cwd, model="gpt-5.6-terra", branch="main", headless=True):
    ts = "2026-07-12T10:00:0"
    lines = [
        {"timestamp": ts + "0Z", "type": "session_meta", "payload": {
            "session_id": "019f5634-eae4-75f3-bff8-979e32cc7aa1", "id": "019f5634",
            "cwd": cwd, "originator": ("codex_exec" if headless else "codex-tui"),
            "source": ("exec" if headless else "cli"),
            "git": {"branch": branch, "commit_hash": "abc", "repository_url": "x"}}},
        {"timestamp": ts + "1Z", "type": "turn_context", "payload": {"model": model}},
        {"timestamp": ts + "2Z", "type": "response_item", "payload": {
            "type": "function_call", "name": "shell", "arguments": "{}", "call_id": "c1"}},
        {"timestamp": ts + "3Z", "type": "event_msg", "payload": {
            "type": "patch_apply_end", "changes": {"/repo/a.py": {}, "/repo/b.py": {}}, "success": True}},
        {"timestamp": ts + "4Z", "type": "event_msg", "payload": {
            "type": "token_count", "info": {"total_token_usage": {
                "input_tokens": 100, "output_tokens": 40, "cached_input_tokens": 20, "total_tokens": 160}}}},
    ]
    return "\n".join(json.dumps(x) for x in lines) + "\n"


def _codex_dir(root, days_ago=0):
    d = datetime.date.today() - datetime.timedelta(days=days_ago)
    dd = root / f"{d.year:04d}" / f"{d.month:02d}" / f"{d.day:02d}"
    dd.mkdir(parents=True, exist_ok=True)
    return dd


class TestCodexAdapterRead(unittest.TestCase):
    def test_read_maps_all_fields(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout-x.jsonl"
            p.write_text(_codex_rollout("/repo", branch="dev"), encoding="utf-8")
            c = adapters.CodexAdapter().read(p)
            self.assertEqual(c["vendor"], "codex")
            self.assertEqual(c["model"], "gpt-5.6-terra")
            self.assertEqual((c["in_tok"], c["out_tok"], c["cache"]), (100, 40, 20))
            self.assertEqual(c["branch"], "dev")
            self.assertIn("shell", c["tools"])
            self.assertEqual(c["files"], ["/repo/a.py", "/repo/b.py"])
            self.assertEqual(c["origin"], "subagent")       # headless exec
            self.assertEqual(c["last_ts"], "2026-07-12T10:00:04Z")  # 마지막 내용 ts
            self.assertEqual(c["id"], "019f5634")

    def test_interactive_is_terminal(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout-y.jsonl"
            p.write_text(_codex_rollout("/repo", headless=False), encoding="utf-8")
            self.assertEqual(adapters.CodexAdapter().read(p)["origin"], "terminal")

    def test_first_ts_and_duration_source(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout-z.jsonl"
            p.write_text(_codex_rollout("/repo"), encoding="utf-8")
            c = adapters.CodexAdapter().read(p)
            self.assertEqual(c["first_ts"], "2026-07-12T10:00:00Z")
            self.assertEqual(c["last_ts"], "2026-07-12T10:00:04Z")

    def test_deep_reads_past_truncation(self):
        # 라이브 폴링은 head+tail 절삭(성능), 사후 계측(deep)은 전량 — 중간 툴 호출로 검증
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout-big.jsonl"
            mid_tool = json.dumps({"timestamp": "2026-07-12T10:00:02Z", "type": "response_item",
                                   "payload": {"type": "function_call", "name": "shell",
                                               "arguments": "{}", "call_id": "mid"}})
            filler = json.dumps({"timestamp": "2026-07-12T10:00:02Z", "type": "noise",
                                 "payload": {"pad": "x" * 200}})
            body = _codex_rollout("/repo").splitlines()
            # 중간 툴을 head 64KB·tail 2MB 절삭 바깥(파일 한가운데)에 심는다
            doc = "\n".join([body[0]] + [filler] * 22000 + [mid_tool] * 3
                            + [filler] * 23000 + body[1:]) + "\n"
            p.write_text(doc, encoding="utf-8")
            self.assertGreater(p.stat().st_size, 8_000_000)
            shallow = adapters.CodexAdapter().read(p)
            deep = adapters.CodexAdapter().read(p, deep=True)
            self.assertEqual(deep["tools"].get("shell"), 4)         # 중간 3 + 원본 1
            self.assertLess(shallow["tools"].get("shell", 0), 4)    # 절삭이 중간을 놓침
            self.assertEqual(deep["first_ts"], "2026-07-12T10:00:00Z")
            self.assertEqual(shallow["first_ts"], "2026-07-12T10:00:00Z")  # head에 line-1


class TestCodexAdapterDiscover(unittest.TestCase):
    def test_filters_by_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); dd = _codex_dir(root)
            want, other = str(root / "want"), str(root / "other")
            (dd / "rollout-mine.jsonl").write_text(_codex_rollout(want), encoding="utf-8")
            (dd / "rollout-other.jsonl").write_text(_codex_rollout(other), encoding="utf-8")
            refs = adapters.CodexAdapter(root=root).discover(want, window_min=60)
            self.assertEqual([r.name for r in refs], ["rollout-mine.jsonl"])

    def test_respects_window(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); dd = _codex_dir(root)
            want = str(root / "want")
            old = dd / "rollout-old.jsonl"
            old.write_text(_codex_rollout(want), encoding="utf-8")
            past = time.time() - 3600
            os.utime(old, (past, past))
            self.assertEqual(adapters.CodexAdapter(root=root).discover(want, window_min=30), [])

    def test_wide_window_reaches_old_date_dirs(self):
        # 광역 스윕(observatory)이 오늘/어제 너머 날짜 폴더도 봄 — warren Round One 누락 회귀
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); dd = _codex_dir(root, days_ago=3)
            want = str(root / "want")
            old = dd / "rollout-r1.jsonl"
            old.write_text(_codex_rollout(want), encoding="utf-8")
            past = time.time() - 3 * 86400
            os.utime(old, (past, past))
            self.assertEqual(adapters.CodexAdapter(root=root).discover(want, window_min=60), [])
            refs = adapters.CodexAdapter(root=root).discover(want, window_min=7 * 24 * 60)
            self.assertEqual([r.name for r in refs], ["rollout-r1.jsonl"])


class TestSnapshot(unittest.TestCase):
    def test_normalizes_and_isolates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); dd = _codex_dir(root)
            want = str(root / "want")
            (dd / "rollout-a.jsonl").write_text(_codex_rollout(want), encoding="utf-8")
            cells = adapters.snapshot(want, window_min=60,
                                      adapters=[adapters.CodexAdapter(root=root)])
            self.assertEqual(len(cells), 1)
            self.assertEqual(cells[0]["vendor"], "codex")

    def test_survives_a_broken_adapter(self):
        class Boom(adapters.Adapter):
            name = "boom"
            def available(self):
                return True
            def discover(self, cwd, window_min=30.0):
                raise RuntimeError("boom")
        self.assertEqual(adapters.snapshot("/x", adapters=[Boom()]), [])


def _agy_dir(root, uuid="42616554-2857-42c7-8035-642b84d95edc"):
    logs = root / "brain" / uuid / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return logs / "transcript_full.jsonl", uuid


def _pb_tag(f, wt):
    return _pb_varint_enc((f << 3) | wt)


def _pb_varint_enc(x):
    out = b""
    while True:
        b7 = x & 0x7F
        x >>= 7
        out += bytes([b7 | (0x80 if x else 0)])
        if not x:
            return out


def _pb_msg(f, payload: bytes) -> bytes:
    return _pb_tag(f, 2) + _pb_varint_enc(len(payload)) + payload


def _pb_int(f, v) -> bytes:
    return _pb_tag(f, 0) + _pb_varint_enc(v)


def _agy_gen_blob(in_tok, out_tok, model="Test Model (X)"):
    """실물 gen_metadata 모양의 최소 blob: 1{ 4{2:in 3:out} 21:"model" }"""
    stats = _pb_int(2, in_tok) + _pb_int(3, out_tok)
    body = _pb_msg(4, stats) + _pb_msg(21, model.encode())
    return _pb_msg(1, body)


def _agy_sidecar(root, uuid, blobs):
    conv = root / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(conv / f"{uuid}.db")
    conn.execute("CREATE TABLE gen_metadata (idx integer, data blob, size integer NOT NULL DEFAULT 0, PRIMARY KEY (idx))")
    for i, b in enumerate(blobs):
        conn.execute("INSERT INTO gen_metadata VALUES (?,?,?)", (i, b, len(b)))
    conn.commit()
    conn.close()


def _agy_transcript(cwd):
    lines = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
         "status": "DONE", "created_at": "2026-07-12T10:00:00Z", "content": "go"},
        {"step_index": 1, "source": "MODEL", "type": "VIEW_FILE", "status": "DONE",
         "created_at": "2026-07-12T10:00:05Z",
         "tool_calls": [{"name": "view_file", "args": {"AbsolutePath": cwd + "/a.py", "toolSummary": "x"}}]},
        {"step_index": 2, "source": "MODEL", "type": "RUN_COMMAND", "status": "DONE",
         "created_at": "2026-07-12T10:00:09Z",
         "tool_calls": [{"name": "run_command", "args": {"Cwd": cwd, "CommandLine": "ls"}}]},
    ]
    return "\n".join(json.dumps(x) for x in lines) + "\n"


class TestAgyAdapter(unittest.TestCase):
    def test_read_tier1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tp, uuid = _agy_dir(root)
            tp.write_text(_agy_transcript("/repo"), encoding="utf-8")
            c = adapters.AgyAdapter(root=root).read(tp)
            self.assertEqual(c["vendor"], "agy")
            self.assertEqual(c["id"], uuid[:8])
            self.assertIsNone(c["model"])            # Tier-1: model/토큰 없음 (protobuf 후속)
            # 미측정은 0이 아니라 None — 관제탑이 '—'로 표시 (표시 정직성)
            self.assertIsNone(c["in_tok"])
            self.assertIsNone(c["out_tok"])
            self.assertIsNone(c["cache"])
            self.assertEqual(c["origin"], "terminal")
            self.assertIn("view_file", c["tools"])
            self.assertIn("run_command", c["tools"])
            self.assertIn("/repo/a.py", c["files"])
            self.assertEqual(c["last_ts"], "2026-07-12T10:00:09Z")

    def test_read_tier2_sidecar_tokens_and_model(self):
        # 사이드카 conversations/<uuid>.db의 protobuf에서 model·in/out — 요청별 합산, 마지막 모델
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tp, uuid = _agy_dir(root)
            tp.write_text(_agy_transcript("/repo"), encoding="utf-8")
            _agy_sidecar(root, uuid, [
                _agy_gen_blob(16768, 990, model="Gemini 3.5 Flash (Medium)"),
                _agy_gen_blob(17868, 94, model="Gemini 3.5 Flash (Medium)"),
            ])
            c = adapters.AgyAdapter(root=root).read(tp)
            self.assertEqual(c["model"], "Gemini 3.5 Flash (Medium)")
            self.assertEqual(c["in_tok"], 16768 + 17868)   # 요청별 입력 합산 (1.4.2)
            self.assertEqual(c["out_tok"], 990 + 94)       # 요청별 출력 합산 (1.4.3)
            self.assertIsNone(c["cache"])                  # cache 분해는 온디스크에 없음 → '—'

    def test_read_tier2_corrupt_blob_isolated(self):
        # 깨진 blob 하나가 나머지 관측을 막지 않는다 · DB 전체 실패는 Tier-1 폴백(None)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tp, uuid = _agy_dir(root)
            tp.write_text(_agy_transcript("/repo"), encoding="utf-8")
            _agy_sidecar(root, uuid, [b"\xff\xff\xff", _agy_gen_blob(100, 40)])
            c = adapters.AgyAdapter(root=root).read(tp)
            self.assertEqual((c["in_tok"], c["out_tok"]), (100, 40))
            self.assertEqual(c["model"], "Test Model (X)")

    def test_discover_cwd_join(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            want, other = str(root / "want"), str(root / "elsewhere")
            tp1, u1 = _agy_dir(root, "11111111-aaaa-4ff3-8300-4ce98590345d")
            tp1.write_text(_agy_transcript(want), encoding="utf-8")
            tp2, u2 = _agy_dir(root, "22222222-bbbb-4ff3-8300-4ce98590345d")
            tp2.write_text(_agy_transcript(other), encoding="utf-8")
            refs = adapters.AgyAdapter(root=root).discover(want, window_min=100000)
            self.assertEqual([r.parents[2].name for r in refs], [u1])


def _grok_session(sessions_root, cwd, sid="019f5915-7a7a-7011-8084-3587d6b01ed6",
                  model="grok-4.5", branch="main", parent=None):
    from urllib.parse import quote
    d = sessions_root / quote(str(Path(cwd)), safe="") / sid
    d.mkdir(parents=True, exist_ok=True)
    summary = {
        "info": {"id": sid, "cwd": cwd},
        "created_at": "2026-07-13T01:26:47.838552Z",
        "updated_at": "2026-07-13T01:26:52.074360Z",
        "last_active_at": "2026-07-13T01:26:52.074360Z",
        "num_messages": 8, "current_model_id": model, "head_branch": branch,
        "agent_name": "grok-build-plan", "reasoning_effort": "high",
    }
    if parent:
        summary["parent_session_id"] = parent
    (d / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (d / "signals.json").write_text(json.dumps({
        "contextTokensUsed": 13573, "contextWindowTokens": 500000,
        "toolCallCount": 1, "toolsUsed": ["read_file"], "primaryModelId": model,
    }), encoding="utf-8")
    updates = [
        {"method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call", "toolCallId": "c1", "title": "read_file",
            "rawInput": {"target_file": cwd + "/README.md"}}}},
        {"method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "c1", "kind": "read",
            "locations": [{"path": cwd + "/README.md"}]}}},
    ]
    (d / "updates.jsonl").write_text("\n".join(json.dumps(x) for x in updates) + "\n", encoding="utf-8")
    return d


class TestGrokAdapter(unittest.TestCase):
    def test_read_maps_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = _grok_session(root, "/repo", branch="dev")
            c = adapters.GrokAdapter(root=root).read(d)
            self.assertEqual(c["vendor"], "grok")
            self.assertEqual(c["model"], "grok-4.5")
            self.assertEqual(c["branch"], "dev")
            self.assertEqual(c["in_tok"], 13573)                # signals.contextTokensUsed
            self.assertIsNone(c["out_tok"])                     # grok은 out/cache를 안 남김 → 미측정(—)
            self.assertIsNone(c["cache"])
            self.assertEqual(c["tools"], {"read_file": 1})      # 초기 tool_call만 카운트
            self.assertEqual(c["files"], ["/repo/README.md"])   # locations[].path
            self.assertEqual(c["origin"], "terminal")
            self.assertEqual(c["last_ts"], "2026-07-13T01:26:52.074360Z")
            self.assertEqual(c["id"], "019f5915")

    def test_subagent_via_parent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = _grok_session(root, "/repo", sid="child-abc", parent="parent-xyz")
            self.assertEqual(adapters.GrokAdapter(root=root).read(d)["origin"], "subagent")

    def test_discover_filters_by_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _grok_session(root, "/want", sid="s-mine")
            _grok_session(root, "/other", sid="s-other")
            refs = adapters.GrokAdapter(root=root).discover("/want", window_min=60)
            self.assertEqual([r.name for r in refs], ["s-mine"])

    def test_respects_window(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = _grok_session(root, "/want")
            past = time.time() - 3600
            os.utime(d / "summary.json", (past, past))
            self.assertEqual(adapters.GrokAdapter(root=root).discover("/want", window_min=30), [])


def _opencode_db(root, cwd="/repo", sid="ses_test", model_id="solar-open2",
                 tokens=(8858, 73, 6432), updated_ms=None, archived=False, parent=None,
                 tool="read", filepath="/repo/README.md"):
    import sqlite3
    conn = sqlite3.connect(root / "opencode.db")
    conn.execute("CREATE TABLE IF NOT EXISTS session (id TEXT, directory TEXT, model TEXT, "
                 "parent_id TEXT, tokens_input INT, tokens_output INT, tokens_cache_read INT, "
                 "time_updated INT, time_archived INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS part (message_id TEXT, session_id TEXT, data TEXT)")
    if updated_ms is None:
        updated_ms = int(time.time() * 1000)
    conn.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?)", (
        sid, cwd, json.dumps({"id": model_id, "providerID": "upstage", "variant": "default"}),
        parent, tokens[0], tokens[1], tokens[2], updated_ms, (1 if archived else None)))
    conn.execute("INSERT INTO part VALUES (?,?,?)", ("msg1", sid, json.dumps(
        {"type": "tool", "tool": tool, "state": {"input": {"filePath": filepath}}})))
    conn.commit(); conn.close()


class TestOpenCodeAdapter(unittest.TestCase):
    def test_read_maps_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _opencode_db(root)
            c = adapters.OpenCodeAdapter(root=root).read("ses_test")
            self.assertEqual(c["vendor"], "opencode")
            self.assertEqual(c["model"], "solar-open2")            # model JSON blob → id
            self.assertEqual((c["in_tok"], c["out_tok"], c["cache"]), (8858, 73, 6432))
            self.assertEqual(c["tools"], {"read": 1})
            self.assertEqual(c["files"], ["/repo/README.md"])
            self.assertEqual(c["origin"], "terminal")
            self.assertTrue((c["last_ts"] or "").endswith("Z"))    # epoch ms → ISO

    def test_discover_filters_by_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            want, other = str(root / "want"), str(root / "other")
            _opencode_db(root, cwd=want, sid="ses_mine")
            _opencode_db(root, cwd=other, sid="ses_other")
            self.assertEqual(adapters.OpenCodeAdapter(root=root).discover(want, window_min=60),
                             ["ses_mine"])

    def test_respects_window(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _opencode_db(root, cwd="/want", sid="ses_old",
                         updated_ms=int((time.time() - 3600) * 1000))
            self.assertEqual(adapters.OpenCodeAdapter(root=root).discover("/want", window_min=30), [])

    def test_subagent_via_parent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _opencode_db(root, sid="ses_child", parent="ses_parent")
            self.assertEqual(adapters.OpenCodeAdapter(root=root).read("ses_child")["origin"], "subagent")

    def test_archived_excluded(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _opencode_db(root, cwd="/want", sid="ses_arch", archived=True)
            self.assertEqual(adapters.OpenCodeAdapter(root=root).discover("/want", window_min=60), [])

    # --- canonical cell identity (organum-code harness 계약, measurement replay seam 수리) ---

    def test_cell_identity_byte_identical_to_harness(self):
        # organum-code src/organum-identity.ts deriveCellIdentity와 바이트 동일해야 두-렌즈 조인.
        # 정본 벡터: measurement replay의 실제 root 세션 → canonical cell.
        self.assertEqual(
            adapters.opencode_cell_identity("ses_07d5c1b12ffe35QOEaxfAxEr4s"),
            "oc-7efc0fcdb45c9e32208f096b892efb9d8fc0")
        self.assertIsNone(adapters.opencode_cell_identity(""))
        self.assertIsNone(adapters.opencode_cell_identity(None))

    def test_read_keys_root_session_by_canonical_identity(self):
        # parent 없는 root 세션 → cell id = 파생 canonical, session_id = raw 보존.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _opencode_db(root, cwd="/repo", sid="ses_07d5c1b12ffe35QOEaxfAxEr4s")
            c = adapters.OpenCodeAdapter(root=root).read("ses_07d5c1b12ffe35QOEaxfAxEr4s")
            self.assertEqual(c["id"], "oc-7efc0fcdb45c9e32208f096b892efb9d8fc0")
            self.assertEqual(c["session_id"], "ses_07d5c1b12ffe35QOEaxfAxEr4s")

    def test_child_collapses_to_root_canonical_identity(self):
        # root + child 세션(같은 directory) → 둘 다 같은 canonical cell로 귀속(하나의 유기체).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _opencode_db(root, cwd="/repo", sid="ses_rootaaaaaaaaaaaaaaaaaaaaaa")
            _opencode_db(root, cwd="/repo", sid="ses_childbbbbbbbbbbbbbbbbbbbbb",
                         parent="ses_rootaaaaaaaaaaaaaaaaaaaaaa")
            ad = adapters.OpenCodeAdapter(root=root)
            root_id = ad.read("ses_rootaaaaaaaaaaaaaaaaaaaaaa")["id"]
            child_id = ad.read("ses_childbbbbbbbbbbbbbbbbbbbbb")["id"]
            self.assertEqual(root_id, adapters.opencode_cell_identity("ses_rootaaaaaaaaaaaaaaaaaaaaaa"))
            self.assertEqual(child_id, root_id)   # 같은 root → 같은 canonical cell

    def test_broken_chain_fails_closed_to_raw(self):
        # parent가 관측 DB에 없음 → root 미해석 → raw sid[:8]로 fail-closed(정직한 미귀속, oc- 아님).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _opencode_db(root, cwd="/repo", sid="ses_orphanxxxxxxxx", parent="ses_missing")
            c = adapters.OpenCodeAdapter(root=root).read("ses_orphanxxxxxxxx")
            self.assertEqual(c["id"], "ses_orph")            # sid[:8], 파생 안 함
            self.assertFalse(c["id"].startswith("oc-"))

    def test_parent_cycle_fails_closed(self):
        # 순환(a→b→a) → fail-closed → raw id.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _opencode_db(root, cwd="/repo", sid="ses_cyaaaaaaaaaa", parent="ses_cybbbbbbbbbb")
            _opencode_db(root, cwd="/repo", sid="ses_cybbbbbbbbbb", parent="ses_cyaaaaaaaaaa")
            c = adapters.OpenCodeAdapter(root=root).read("ses_cyaaaaaaaaaa")
            self.assertEqual(c["id"], "ses_cyaa")
            self.assertFalse(c["id"].startswith("oc-"))

    def test_root_walk_is_directory_scoped(self):
        # parent가 다른 directory에 있으면 해석 불가 → fail-closed(하네스 directory-scope 계약).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _opencode_db(root, cwd="/want", sid="ses_scopedchildxx", parent="ses_scopedparent")
            _opencode_db(root, cwd="/other", sid="ses_scopedparent")   # 다른 directory
            c = adapters.OpenCodeAdapter(root=root).read("ses_scopedchildxx")
            self.assertFalse(c["id"].startswith("oc-"))      # cross-directory root 안 씀


def _claude_line(model="claude-fable-5", tool="Bash"):
    return json.dumps({"type": "assistant", "timestamp": "2026-07-12T10:00:00Z", "gitBranch": "main",
                       "message": {"model": model,
                                   "usage": {"input_tokens": 10, "output_tokens": 5,
                                             "cache_read_input_tokens": 3},
                                   "content": [{"type": "tool_use", "name": tool,
                                                "input": {"command": "ls"}}]}}) + "\n"


class TestClaudeAdapterSubagents(unittest.TestCase):
    """in-session 서브에이전트 = <부모세션uuid>/subagents/agent-*.jsonl — 발견·계보(parent)까지.
    (실측: 이 파일의 entrypoint는 'cli'라 sdk-cli 휴리스틱으로는 안 잡힌다 → 경로 판별.)"""

    def _tree(self, root, cwd=None):
        from organum import inspect as ins
        target = Path(cwd) if cwd is not None else (root / "want_cwd")
        target.mkdir(parents=True, exist_ok=True)
        proj = root / ins._mangle(target)
        proj.mkdir(parents=True)
        (proj / "aaaa1111-2222-3333.jsonl").write_text(_claude_line(), encoding="utf-8")
        sub = proj / "aaaa1111-2222-3333" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-deadbeef99.jsonl").write_text(
            _claude_line(model="claude-opus-4-8", tool="Read"), encoding="utf-8")
        return ins, target, proj

    def test_discover_includes_subagents(self):
        with tempfile.TemporaryDirectory() as td:
            ins, target, _proj = self._tree(Path(td))
            orig = ins.CLAUDE_PROJECTS
            ins.CLAUDE_PROJECTS = Path(td)
            try:
                refs = adapters.ClaudeAdapter().discover(target, window_min=60)
            finally:
                ins.CLAUDE_PROJECTS = orig
            self.assertEqual(sorted(p.name for p in refs),
                             ["aaaa1111-2222-3333.jsonl", "agent-deadbeef99.jsonl"])

    def test_read_subagent_sets_origin_and_parent(self):
        with tempfile.TemporaryDirectory() as td:
            _ins, _target, proj = self._tree(Path(td))
            p = proj / "aaaa1111-2222-3333" / "subagents" / "agent-deadbeef99.jsonl"
            c = adapters.ClaudeAdapter().read(p)
            self.assertEqual(c["origin"], "subagent")
            self.assertEqual(c["parent"], "aaaa1111")     # 경로에서 확정 — 휴리스틱 불요
            self.assertEqual(c["id"], "deadbeef")         # 'agent-' 접두 벗긴 id
            self.assertEqual(c["model"], "claude-opus-4-8")
            self.assertEqual((c["in_tok"], c["out_tok"], c["cache"]), (10, 5, 3))

    def test_read_terminal_has_no_parent(self):
        with tempfile.TemporaryDirectory() as td:
            _ins, _target, proj = self._tree(Path(td))
            c = adapters.ClaudeAdapter().read(proj / "aaaa1111-2222-3333.jsonl")
            self.assertEqual(c["origin"], "terminal")
            self.assertIsNone(c["parent"])


if __name__ == "__main__":
    unittest.main()


class TestCursorAdapter(unittest.TestCase):
    """Cursor CLI (cursor-agent 2026.08.11 실물 구조 기반 fixture) — chats/<md5(cwd)>
    발견·meta ts·store.db 모델·transcript tool_use·토큰 None(원천 부재) 정직성."""

    CWD = "/want/proj"

    def _tree(self, root: Path, cwd: str | None = None, updated_ms: int | None = None):
        import hashlib
        cwd = str(Path(cwd)) if cwd is not None else str(root / "want" / "proj")
        sid = "aaaa1111-2222-3333-4444-555566667777"
        now_ms = int(time.time() * 1000)
        sess = root / "chats" / hashlib.md5(cwd.encode()).hexdigest() / sid
        sess.mkdir(parents=True)
        (sess / "meta.json").write_text(json.dumps({
            "schemaVersion": 1, "createdAtMs": now_ms - 60000,
            "updatedAtMs": updated_ms if updated_ms is not None else now_ms,
            "cwd": cwd, "hasConversation": True}), encoding="utf-8")
        db = sqlite3.connect(sess / "store.db")
        db.execute("CREATE TABLE blobs (id TEXT, data BLOB)")
        db.execute("INSERT INTO blobs VALUES (?, ?)", ("s1", json.dumps(
            {"role": "system",
             "content": "You are an AI coding assistant, powered by GLM 5.2.\n\nYou are..."}
        ).encode()))
        db.commit(); db.close()
        tr = root / "projects" / "want-proj" / "agent-transcripts" / sid
        tr.mkdir(parents=True)
        lines = [
            {"role": "user", "message": {"content": [{"type": "text", "text": "do it"}]}},
            {"role": "assistant", "message": {"content": [
                {"type": "text", "text": "ok"},
                {"type": "tool_use", "name": "Shell", "input": {"command": "ls"}},
                {"type": "tool_use", "name": "Read", "input": {"path": "a.txt"}}]}},
            {"type": "turn_ended", "status": "success"},
        ]
        (tr / f"{sid}.jsonl").write_text(
            "\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")
        return sid, cwd

    def test_discover_and_read(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sid, cwd = self._tree(root)
            ad = adapters.CursorAdapter(root=root)
            refs = ad.discover(cwd, window_min=30)
            self.assertEqual(len(refs), 1)
            c = ad.read(refs[0])
            self.assertEqual(c["vendor"], "cursor")
            self.assertEqual(c["session_id"], sid)
            self.assertEqual(c["model"], "GLM 5.2")            # 소수점 버전 보존
            self.assertEqual(c["tools"], {"Shell": 1, "Read": 1})
            self.assertEqual(c["files"], ["a.txt"])
            self.assertIsNotNone(c["first_ts"])
            self.assertIsNotNone(c["last_ts"])
            # 토큰은 디스크 원천 부재 — 0이 아니라 None(미측정 '—')이어야 한다
            self.assertIsNone(c["in_tok"])
            self.assertIsNone(c["out_tok"])
            self.assertIsNone(c["cache"])

    def test_discover_cwd_cross_check_and_window(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # meta.cwd가 다른 세션(md5 dir만 우연 일치 시나리오)은 걸러진다
            import hashlib
            sid, cwd = self._tree(root)
            fake = root / "chats" / hashlib.md5(cwd.encode()).hexdigest() / "bbbb"
            fake.mkdir()
            (fake / "meta.json").write_text(json.dumps(
                {"cwd": str(root / "other"), "updatedAtMs": int(time.time() * 1000)}), encoding="utf-8")
            ad = adapters.CursorAdapter(root=root)
            self.assertEqual(len(ad.discover(cwd, window_min=30)), 1)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, cwd = self._tree(root, updated_ms=int(time.time() * 1000) - 3 * 3600 * 1000)
            ad = adapters.CursorAdapter(root=root)
            self.assertEqual(ad.discover(cwd, window_min=30), [])   # 창 밖
            self.assertEqual(len(ad.discover(cwd, window_min=600)), 1)


class TestLatestTribeSpecs202611(unittest.TestCase):
    """Regression suite for late-2026 6-tribe + Gemini CLI session formats."""

    def test_grok_1_0_usage_json_full_tokens_and_reasoning(self):
        from urllib.parse import quote
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cwd = "/tmp/my-proj"
            sess = root / quote(cwd, safe="") / "01a220e6-test"
            sess.mkdir(parents=True)
            (sess / "summary.json").write_text(json.dumps({
                "info": {"id": "01a220e6-test", "cwd": cwd},
                "current_model_id": "grok-4.7-build-fast",
                "created_at": "2026-11-28T10:00:00Z",
                "last_active_at": "2026-11-28T10:12:00Z",
                "head_branch": "main",
            }), encoding="utf-8")
            (sess / "usage.json").write_text(json.dumps({
                "sessionId": "01a220e6-test",
                "session": {
                    "inputTokens": 1540488,
                    "outputTokens": 57245,
                    "cachedReadTokens": 1378432,
                    "cacheCreationTokens": 1200,
                    "reasoningTokens": 44268,
                    "primaryModelId": "grok-4.7-build-fast",
                },
            }), encoding="utf-8")
            (sess / "signals.json").write_text(json.dumps({
                "contextTokensUsed": 50000,
                "toolsUsed": {"read_file": 7, "bash": 3},
            }), encoding="utf-8")
            ad = adapters.GrokAdapter(root=root)
            refs = ad.discover(cwd, window_min=60)
            self.assertEqual(len(refs), 1)
            c = ad.read(refs[0])
            self.assertEqual(c["model"], "grok-4.7-build-fast")
            self.assertEqual(c["in_tok"], 1540488)
            self.assertEqual(c["out_tok"], 57245)
            self.assertEqual(c["cache"], 1378432)
            self.assertEqual(c["cache_write"], 1200)
            self.assertEqual(c["reasoning_tok"], 44268)
            self.assertEqual(c["tools"], {"read_file": 7, "bash": 3})

    def test_agy_1_5_plain_json_cache_and_model(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sid = "8f38d076-test"
            logs = root / "brain" / sid / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            tp = logs / "transcript_full.jsonl"
            events = [
                {"type": "user", "created_at": "2026-11-28T14:00:00Z", "content": "hi"},
                {
                    "type": "assistant", "created_at": "2026-11-28T14:02:00Z",
                    "model": "Claude Opus 5.5", "input_tokens": 50000, "output_tokens": 2500,
                    "cache_read_tokens": 42000,
                    "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/ws/a.py"}}],
                },
                {
                    "type": "assistant", "created_at": "2026-11-28T14:05:00Z",
                    "model": "Claude Opus 5.5", "input_tokens": 60000, "output_tokens": 1500,
                    "cache_read_tokens": 55000,
                    "tool_calls": [{"name": "edit_file", "args": {"Path": "/tmp/other/b.py"}}],
                },
            ]
            tp.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            ad = adapters.AgyAdapter(root=root)
            refs = ad.discover("/tmp/ws", window_min=60)
            self.assertEqual(len(refs), 1)
            c = ad.read(refs[0])
            self.assertEqual(c["model"], "Claude Opus 5.5")
            self.assertEqual((c["in_tok"], c["out_tok"], c["cache"]), (110000, 4000, 97000))
            self.assertEqual(c["files"], ["/tmp/other/b.py", "/tmp/ws/a.py"])

            # snapshot_touched finds this session even when querying /tmp/other
            touched = adapters.snapshot_touched("/tmp/other", window_min=60, adapters=[ad])
            self.assertEqual(len(touched), 1)
            self.assertEqual(touched[0]["session_id"], sid)

    def test_gemini_cli_adapter_discover_and_read(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cwd = "/tmp/gem-proj"
            proj = root / "gem-proj"
            chats = proj / "chats"
            chats.mkdir(parents=True)
            (proj / ".project_root").write_text(cwd + "\n", encoding="utf-8")
            sess = chats / "session-2026-11-28T10-00-abcd1234.json"
            sess.write_text(json.dumps({
                "sessionId": "abcd1234-5678",
                "startTime": "2026-11-28T10:00:00Z",
                "lastUpdated": "2026-11-28T10:15:00Z",
                "messages": [
                    {"type": "user", "content": "check"},
                    {
                        "type": "gemini",
                        "model": "gemini-3.1-pro-preview",
                        "tokens": {"input": 12370, "output": 898, "cached": 9465, "thoughts": 551, "total": 13819},
                        "toolCalls": [{"name": "read_file", "args": {"file_path": "/tmp/gem-proj/main.py"}}],
                    },
                ],
            }), encoding="utf-8")
            ad = adapters.GeminiAdapter(root=root)
            refs = ad.discover(cwd, window_min=60)
            self.assertEqual(len(refs), 1)
            c = ad.read(refs[0])
            self.assertEqual(c["vendor"], "gemini")
            self.assertEqual(c["model"], "gemini-3.1-pro-preview")
            self.assertEqual((c["in_tok"], c["out_tok"], c["cache"], c["reasoning_tok"]), (12370, 898, 9465, 551))
            self.assertEqual(c["tools"], {"read_file": 1})
            self.assertEqual(c["files"], ["/tmp/gem-proj/main.py"])

    def test_codex_0_172_workspace_roots_cache_write_and_reasoning(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            today = time.strftime("%Y/%m/%d")
            dd = root / today
            dd.mkdir(parents=True)
            fp = dd / "rollout-2026-11-28-test.jsonl"
            lines = [
                {
                    "timestamp": "2026-11-28T10:00:00Z", "type": "session_meta",
                    "payload": {"id": "cx-172", "cwd": "/tmp/primary", "runtime_workspace_roots": ["/tmp/primary", "/tmp/secondary"]},
                },
                {"timestamp": "2026-11-28T10:01:00Z", "type": "turn_context", "payload": {"model": "gpt-5.8-codex"}},
                {
                    "timestamp": "2026-11-28T10:05:00Z", "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": {
                            "input_tokens": 200000, "output_tokens": 8000,
                            "cached_input_tokens": 180000, "cache_write_input_tokens": 5000,
                            "reasoning_output_tokens": 3200,
                        }},
                    },
                },
            ]
            fp.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            ad = adapters.CodexAdapter(root=root)
            self.assertEqual(len(ad.discover("/tmp/secondary", window_min=60)), 1)
            c = ad.read(fp)
            self.assertEqual(c["model"], "gpt-5.8-codex")
            self.assertEqual((c["in_tok"], c["out_tok"], c["cache"], c["cache_write"], c["reasoning_tok"]),
                             (200000, 8000, 180000, 5000, 3200))
