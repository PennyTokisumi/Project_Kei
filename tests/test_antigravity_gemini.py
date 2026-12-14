"""Antigravity Gemini 集成测试（全部脱网，不依赖真实桌面端）"""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import config
from plugins.agent import antigravity_gemini as ag


class TestConfigDefaults:
    def test_default_model_is_hydrogen_medium(self):
        assert type(config).model_fields["antigravity_model"].default == "gemini-4-hydrogen-medium"

    def test_default_project_title_and_timeout(self):
        assert type(config).model_fields["antigravity_project_id"].default == "outside-of-project"
        assert type(config).model_fields["antigravity_title"].default == "Kei × Gemini"
        assert type(config).model_fields["antigravity_timeout"].default == 300
        assert type(config).model_fields["antigravity_sandbox_dir"].default.endswith("Gemini")


class TestPersonaAndSeed:
    def test_persona_has_no_claude_and_mentions_gemini(self):
        from plugins.llm_chat.persona import PERSONA_PROMPT

        assert "claude" not in PERSONA_PROMPT.lower()
        assert "Gemini" in PERSONA_PROMPT
        assert "@Kei Gemini" in PERSONA_PROMPT


class TestHubDiscovery:
    def test_picks_newest_alive_language_server(self, tmp_path):
        old_hub = tmp_path / "hub_1001.json"
        old_hub.write_text(
            json.dumps({"pid": 1001, "httpPort": 1001, "csrfToken": "tok-old", "lsVersion": "2.39.0"}),
            encoding="utf-8",
        )
        dead_hub = tmp_path / "hub_2002.json"
        dead_hub.write_text(
            json.dumps({"pid": 2002, "httpPort": 2002, "csrfToken": "tok-dead", "lsVersion": "2.40.0"}),
            encoding="utf-8",
        )
        live_hub = tmp_path / "hub_3003.json"
        live_hub.write_text(
            json.dumps({"pid": 3003, "httpPort": 3003, "csrfToken": "tok-live", "lsVersion": "2.40.0"}),
            encoding="utf-8",
        )
        os.utime(old_hub, (1000, 1000))
        os.utime(live_hub, (2000, 2000))
        os.utime(dead_hub, (3000, 3000))

        hub = ag.discover_active_hub(
            tmp_path,
            pid_checker=lambda pid: pid in (1001, 3003),
        )
        assert hub is not None
        assert hub.pid == 3003
        assert hub.http_port == 3003
        assert hub.csrf_token == "tok-live"
        assert "tok-live" not in repr(hub)

    def test_returns_none_when_all_stale_or_missing(self, tmp_path):
        stale = tmp_path / "hub_9999.json"
        stale.write_text(
            json.dumps({"pid": 9999, "httpPort": 9999, "csrfToken": "secret"}),
            encoding="utf-8",
        )
        assert ag.discover_active_hub(tmp_path, pid_checker=lambda _p: False) is None
        assert ag.discover_active_hub(tmp_path / "nonexistent") is None

    def test_skips_malformed_hub_file(self, tmp_path):
        bad = tmp_path / "hub_1.json"
        bad.write_text("{not-json", encoding="utf-8")
        good = tmp_path / "hub_2.json"
        good.write_text(
            json.dumps({"pid": 2, "httpPort": 2222, "csrfToken": "ok-tok"}),
            encoding="utf-8",
        )
        os.utime(good, (1000, 1000))
        os.utime(bad, (2000, 2000))

        hub = ag.discover_active_hub(tmp_path, pid_checker=lambda pid: pid == 2)
        assert hub is not None
        assert hub.http_port == 2222


class TestArgsAndEnv:
    def test_build_agentapi_env_strips_inherited_vars(self):
        hub = ag.HubInfo(pid=1, http_port=12462, csrf_token="secret-csrf")
        env = ag.build_agentapi_env(
            hub,
            project_id="sandbox-proj",
            base_env={
                "PATH": "C:\\Windows",
                "ANTIGRAVITY_CONVERSATION_ID": "should-be-removed",
                "ANTIGRAVITY_LS_ADDRESS": "old",
                "ANTIGRAVITY_PROJECT_ID": "old-proj",
            },
        )
        assert "ANTIGRAVITY_CONVERSATION_ID" not in env
        assert env["ANTIGRAVITY_LS_ADDRESS"] == "http://127.0.0.1:12462"
        assert env["ANTIGRAVITY_CSRF_TOKEN"] == "secret-csrf"
        assert env["ANTIGRAVITY_PROJECT_ID"] == "sandbox-proj"
        assert env["PATH"] == "C:\\Windows"

    def test_build_new_conversation_args(self):
        exe = Path(r"C:\antigravity\language_server.exe")
        args = ag.build_new_conversation_args(
            exe,
            "你好",
            title="Kei × Gemini",
            model="gemini-4-hydrogen-medium",
        )
        assert args == [
            str(exe),
            "agentapi",
            "new-conversation",
            "--model=gemini-4-hydrogen-medium",
            "--title=Kei × Gemini",
            "你好",
        ]

    def test_build_send_message_args(self):
        exe = Path(r"C:\antigravity\language_server.exe")
        args = ag.build_send_message_args(exe, "cid-1", "第二轮")
        assert args == [str(exe), "agentapi", "send-message", "cid-1", "第二轮"]


class TestTranscriptExtraction:
    def test_single_turn_extracts_final_answer(self):
        steps = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "hi"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-hydrogen-medium", "content": "POC_ROUND_1_OK"},
        ]
        res = ag.extract_turn_result(steps, baseline_step=-1)
        assert res["final_text"] == "POC_ROUND_1_OK"
        assert res["model"] == "gemini-4-hydrogen-medium"
        assert res["pending_tools"] == []

    def test_multi_step_tool_call_ignores_generic_and_old_turns(self):
        steps = [
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "旧回复"},
            {"step_index": 4, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "新任务"},
            {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command"}]},
            {"step_index": 6, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "Command output:\nPOC_TOOL_OK"},
            {"step_index": 7, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-hydrogen-medium", "content": "完成：POC_TOOL_OK"},
        ]
        res = ag.extract_turn_result(steps, baseline_step=3)
        assert res["final_text"] == "完成：POC_TOOL_OK"
        assert res["pending_tools"] == []

    def test_detects_pending_tool_when_waiting_for_approval(self):
        steps = [
            {"step_index": 4, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "执行命令"},
            {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command"}]},
        ]
        res = ag.extract_turn_result(steps, baseline_step=3)
        assert res["final_text"] == ""
        assert res["pending_tools"] == ["run_command"]

    def test_reads_transcript_ignoring_partial_line(self, tmp_path):
        p = tmp_path / "transcript.jsonl"
        p.write_text(
            '{"step_index":0,"content":"ok"}\n{"step_index":1,"truncated\n',
            encoding="utf-8",
        )
        steps = ag.read_transcript_steps(p)
        assert len(steps) == 1
        assert ag.max_step_index(steps) == 0


class TestSessionPersistence:
    def test_save_load_reset_roundtrip(self, tmp_path):
        sf = tmp_path / "session.json"
        assert ag.load_session(sf) is None

        ag.save_session(
            "cid-abc",
            title="Kei × Gemini",
            project_id="outside-of-project",
            model="gemini-4-hydrogen-medium",
            message_count=2,
            session_file=sf,
        )
        loaded = ag.load_session(sf)
        assert loaded is not None
        assert loaded["conversation_id"] == "cid-abc"
        assert loaded["message_count"] == 2
        assert loaded["model"] == "gemini-4-hydrogen-medium"

        assert ag.reset_session(sf) is True
        assert ag.load_session(sf) is None
        assert ag.reset_session(sf) is False


class TestAskGeminiOrchestration:
    def _patch_paths(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ag, "_KEI_GEMINI_DIR", tmp_path / "kei_gemini")
        monkeypatch.setattr(ag, "_SESSION_FILE", tmp_path / "kei_gemini" / "session.json")
        monkeypatch.setattr(ag, "_CHAT_LOG", tmp_path / "kei_gemini" / "chat.md")
        monkeypatch.setattr(ag, "_POLL_INTERVAL_SECONDS", 0.01)
        monkeypatch.setattr(ag, "_IDLE_FLUSH_GRACE_SECONDS", 0.02)
        monkeypatch.setattr(ag, "language_server_exe", lambda: tmp_path / "language_server.exe")
        monkeypatch.setattr(
            ag,
            "discover_active_hub",
            lambda: ag.HubInfo(pid=123, http_port=12462, csrf_token="tok"),
        )
        monkeypatch.setattr(
            ag,
            "transcript_path",
            lambda cid: tmp_path / "brain" / cid / "transcript.jsonl",
        )

    @pytest.mark.asyncio
    async def test_first_turn_creates_and_second_turn_reuses_same_conversation(
        self, monkeypatch, tmp_path
    ):
        self._patch_paths(monkeypatch, tmp_path)
        calls = []

        async def fake_run(args, env):
            calls.append((args, env))
            if "new-conversation" in args:
                tpath = tmp_path / "brain" / "cid-001" / "transcript.jsonl"
                tpath.parent.mkdir(parents=True, exist_ok=True)
                tpath.write_text(
                    json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "p1"})
                    + "\n"
                    + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-hydrogen-medium", "content": "第一轮回答"})
                    + "\n",
                    encoding="utf-8",
                )
                return {"response": {"newConversation": {"conversationId": "cid-001"}}}

            tpath = tmp_path / "brain" / "cid-001" / "transcript.jsonl"
            with open(tpath, "a", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "p2"}) + "\n")
                f.write(json.dumps({"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-hydrogen-medium", "content": "第二轮回答"}) + "\n")
            return {"response": {"sendMessage": {"recipientId": "cid-001"}}}

        async def fake_get_conv(hub, cid):
            return {"id": cid, "state": {"runState": "RUN_STATE_IDLE"}}

        monkeypatch.setattr(ag, "_run_agentapi", fake_run)
        monkeypatch.setattr(ag, "get_conversation", fake_get_conv)

        r1 = await ag.ask_gemini("你好", first_turn_preamble="PREAMBLE")
        assert r1.conversation_id == "cid-001"
        assert r1.created_new is True
        assert r1.text == "第一轮回答"
        assert "--model=gemini-4-hydrogen-medium" in calls[0][0]

        r2 = await ag.ask_gemini("继续", first_turn_preamble="PREAMBLE")
        assert r2.conversation_id == "cid-001"
        assert r2.created_new is False
        assert r2.text == "第二轮回答"
        assert calls[1][0][2] == "send-message"
        assert ag.load_session()["message_count"] == 2

    @pytest.mark.asyncio
    async def test_deleted_session_errors_without_creating_new(self, monkeypatch, tmp_path):
        self._patch_paths(monkeypatch, tmp_path)
        ag.save_session("cid-gone", session_file=tmp_path / "kei_gemini" / "session.json")

        called = []

        async def fake_run(args, env):
            called.append(args)
            return {}

        async def fake_get_conv(hub, cid):
            return None  # 404 已删除

        monkeypatch.setattr(ag, "_run_agentapi", fake_run)
        monkeypatch.setattr(ag, "get_conversation", fake_get_conv)

        with pytest.raises(ag.GeminiError, match="reset"):
            await ag.ask_gemini("测试")
        assert called == [], "会话失效时绝不能静默创建第二条会话"

    @pytest.mark.asyncio
    async def test_app_not_running_raises_readable_error(self, monkeypatch, tmp_path):
        self._patch_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(ag, "discover_active_hub", lambda: None)

        with pytest.raises(ag.GeminiError, match="未运行"):
            await ag.ask_gemini("测试")

    @pytest.mark.asyncio
    async def test_timeout_with_pending_tool_reports_approval_hint(
        self, monkeypatch, tmp_path
    ):
        self._patch_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(config, "antigravity_timeout", 15)
        ag.save_session("cid-tool", session_file=tmp_path / "kei_gemini" / "session.json")
        tpath = tmp_path / "brain" / "cid-tool" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text(
            json.dumps({"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "旧"}) + "\n",
            encoding="utf-8",
        )

        # 用递增假时钟立刻触发超时
        clock = {"t": 0.0}

        def fake_monotonic():
            clock["t"] += 10.0
            return clock["t"]

        monkeypatch.setattr(ag.time, "monotonic", fake_monotonic)

        async def fake_run(args, env):
            with open(tpath, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command"}]}
                    )
                    + "\n"
                )
            return {}

        state_seq = iter(["RUN_STATE_IDLE", "RUN_STATE_RUNNING", "RUN_STATE_RUNNING"])

        async def fake_get_conv(hub, cid):
            return {"id": cid, "state": {"runState": next(state_seq, "RUN_STATE_RUNNING")}}

        monkeypatch.setattr(ag, "_run_agentapi", fake_run)
        monkeypatch.setattr(ag, "get_conversation", fake_get_conv)

        with pytest.raises(ag.GeminiError, match="run_command"):
            await ag.ask_gemini("跑命令")


class TestProjectIdResolution:
    def test_explicit_project_id_wins(self, tmp_path):
        assert (
            ag.resolve_project_id(
                "custom-proj-uuid",
                r"H:\Agent\Project\Project_Kei\Gemini",
                projects_dir=tmp_path,
            )
            == "custom-proj-uuid"
        )

    def test_matches_folder_uri_case_insensitively(self, tmp_path):
        (tmp_path / "other.json").write_text(
            json.dumps({
                "id": "other-id",
                "projectResources": {"resources": [{"folderUri": "file:///h%3A/Agent/Project/Gemini"}]},
            }),
            encoding="utf-8",
        )
        (tmp_path / "sandbox.json").write_text(
            json.dumps({
                "id": "sandbox-id-123",
                "projectResources": {
                    "resources": [{"folderUri": "file:///h%3A/Agent/Project/Project_Kei/Gemini"}]
                },
            }),
            encoding="utf-8",
        )

        resolved = ag.resolve_project_id(
            "outside-of-project",
            r"H:\Agent\Project\Project_Kei\Gemini",
            projects_dir=tmp_path,
        )
        assert resolved == "sandbox-id-123"

    def test_matches_git_folder_uri(self, tmp_path):
        (tmp_path / "gitproj.json").write_text(
            json.dumps({
                "id": "git-sandbox-id",
                "projectResources": {
                    "resources": [{"gitFolder": {"folderUri": "file:///H:/Agent/Project/Project_Kei/Gemini"}}]
                },
            }),
            encoding="utf-8",
        )
        assert (
            ag.resolve_project_id(
                "outside-of-project",
                r"H:\Agent\Project\Project_Kei\Gemini",
                projects_dir=tmp_path,
            )
            == "git-sandbox-id"
        )

    def test_falls_back_when_sandbox_not_registered(self, tmp_path):
        assert (
            ag.resolve_project_id(
                "outside-of-project",
                r"H:\Agent\Project\Project_Kei\Gemini",
                projects_dir=tmp_path,
            )
            == "outside-of-project"
        )


class TestAgentGeminiRule:
    @pytest.mark.parametrize("text,expected", [
        ("Gemini 帮我看看", True),
        ("gemini reset", True),
        ("GEMINI 查日志", True),
        ("Claude 帮我看看", False),
        ("今天天气真好", False),
    ])
    def test_gemini_rule_case_insensitive(self, text, expected):
        from plugins.agent import _gemini_rule

        ev = SimpleNamespace(get_plaintext=lambda: text)
        assert _gemini_rule(ev) is expected
