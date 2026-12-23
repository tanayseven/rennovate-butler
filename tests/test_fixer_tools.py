import json
from types import SimpleNamespace

import pytest

from renovate_butler.fixer import Usage, Workspace, checks_from_workflows, run_agent


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\ny = 2\n")
    (tmp_path / ".git").mkdir()
    return Workspace(tmp_path, checks=["echo ok", "exit 3"])


def test_path_escape_rejected(ws):
    for bad in ("../outside.txt", "/etc/passwd", "src/../../x"):
        with pytest.raises(ValueError):
            ws.read_file(bad)
    with pytest.raises(ValueError):
        ws.write_file(".git/config", "pwned")


def test_read_grep_list(ws):
    assert "1: x = 1" in ws.read_file("src/app.py")
    assert ws.grep(r"y =") == "src/app.py:2: y = 2"
    assert ".git" not in ws.list_dir(".")


def test_apply_edit(ws):
    ws.apply_edit("src/app.py", "y = 2", "y = 3")
    assert "y = 3" in ws.read_file("src/app.py")
    with pytest.raises(ValueError, match="exactly once"):
        ws.apply_edit("src/app.py", "nope", "z")


def test_run_check_allowlist(ws):
    assert ws.run_check(0).startswith("exit code 0")
    assert ws.run_check(1).startswith("exit code 3")
    with pytest.raises(ValueError):
        ws.run_check(5)


def test_checks_from_workflows_skips_secret_steps():
    wf = """
jobs:
  test:
    steps:
      - uses: actions/checkout@v4
      - run: uv run pytest
      - run: deploy --token ${{ secrets.TOKEN }}
"""
    assert checks_from_workflows([wf, "::bad yaml::["]) == ["uv run pytest"]


def _call(i, name, **args):
    return SimpleNamespace(
        id=f"c{i}",
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
        model_dump=lambda: {
            "id": f"c{i}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        },
    )


class ScriptedClient:
    def __init__(self, turns):
        self.turns = list(turns)
        self.seen = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.seen.append(kw)
        calls = self.turns.pop(0)
        msg = SimpleNamespace(content="", tool_calls=calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def test_agent_loop_edits_and_finishes(ws):
    client = ScriptedClient(
        [
            [_call(1, "read_file", path="src/app.py")],
            [_call(2, "apply_edit", path="src/app.py", old="y = 2", new="y = 5"), _call(3, "read_file", path="../x")],
            [_call(4, "finish", summary="bump y", explanation="because")],
        ]
    )
    summary, expl = run_agent(client, "m", ws, "ctx", max_turns=10, log=lambda *_: None)
    assert (summary, expl) == ("bump y", "because")
    assert "y = 5" in ws.read_file("src/app.py")
    tool_msgs = [m for m in client.seen[-1]["messages"] if m["role"] == "tool"]
    assert any("escapes" in m["content"] for m in tool_msgs)
    # run_check is hidden unless explicitly allowed
    assert "run_check" not in {t["function"]["name"] for t in client.seen[0]["tools"]}


def test_agent_turn_limit(ws):
    client = ScriptedClient([[_call(i, "list_dir")] for i in range(3)])
    summary, _ = run_agent(client, "m", ws, "ctx", max_turns=3, log=lambda *_: None)
    assert "turn limit" in summary


def test_usage_adds_up_openrouter_responses():
    u = Usage()
    u.add_response(SimpleNamespace(prompt_tokens=1000, completion_tokens=200, cost=0.0042))
    u.add_response(SimpleNamespace(prompt_tokens=1500, completion_tokens=None))  # no cost reported
    u.add_response(None)  # no usage at all still counts the call
    assert (u.calls, u.input_tokens, u.output_tokens, round(u.cost_usd, 6)) == (3, 2500, 200, 0.0042)
    assert u.fields() == {"llm_calls": 3, "input_tokens": 2500, "output_tokens": 200, "cost_usd": 0.0042}
    assert (u + Usage(1, 10, 5, 0.01)).fields()["cost_usd"] == 0.0142


def test_run_agent_records_usage_and_asks_openrouter_for_cost(tmp_path):
    seen = []

    class Client:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        def create(self, **kw):
            seen.append(kw)
            msg = SimpleNamespace(content="", tool_calls=[_call(1, "finish", summary="s", explanation="e")])
            usage = SimpleNamespace(prompt_tokens=800, completion_tokens=50, cost=0.003)
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)

    u = Usage()
    run_agent(Client(), "m", Workspace(tmp_path), "ctx", max_turns=3, log=lambda *_: None, usage=u)
    assert seen[0]["extra_body"] == {"usage": {"include": True}}
    assert (u.calls, u.input_tokens, u.output_tokens, u.cost_usd) == (1, 800, 50, 0.003)


def test_mise_tools_from_workflows():
    from renovate_butler.fixer import mise_tools_from_workflows

    node_only = (
        "jobs:\n  t:\n    steps:\n      - uses: jdx/mise-action@v5\n        with:\n          install_args: node\n"
    )
    everything = "jobs:\n  t:\n    steps:\n      - uses: jdx/mise-action@v5\n"
    no_mise = "jobs:\n  t:\n    steps:\n      - uses: actions/setup-node@v6\n      - run: npm test\n"
    assert mise_tools_from_workflows([node_only]) == ["node"]
    assert mise_tools_from_workflows([node_only, everything]) == []
    assert mise_tools_from_workflows([no_mise, "::bad yaml::["]) is None


def test_checks_run_through_mise_when_the_workflow_uses_it(tmp_path, monkeypatch):
    from renovate_butler import fixer

    (tmp_path / "mise.toml").write_text('[tools]\nnode = "22.22.0"\n')
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(fixer.subprocess, "run", fake_run)
    ws = Workspace(tmp_path, checks=["npm test"], mise_tools=["node"], check_timeout_s=1500)
    assert ws.run_check(0).startswith("exit code 0")
    ws.run_check(0)
    assert calls == [
        ["mise", "trust", "--yes", "."],
        ["mise", "install", "node"],
        ["mise", "exec", "--", "bash", "-eo", "pipefail", "-c", "npm test"],
        ["mise", "exec", "--", "bash", "-eo", "pipefail", "-c", "npm test"],  # tools installed once
    ]


def test_checks_without_mise_run_directly(tmp_path, monkeypatch):
    from renovate_butler import fixer

    calls = []
    monkeypatch.setattr(
        fixer.subprocess,
        "run",
        lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    Workspace(tmp_path, checks=["make test"]).run_check(0)
    assert calls == [["bash", "-eo", "pipefail", "-c", "make test"]]


def _history(n_tools: int, tool_chars: int, context_chars: int = 100) -> list[dict]:
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "T" * context_chars}]
    for i in range(n_tools):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}"}]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": str(i) * tool_chars})
    return msgs


def test_fit_messages_leaves_small_history_alone():
    from renovate_butler.fixer import fit_messages

    msgs = _history(3, 100)
    before = [dict(m) for m in msgs]
    assert fit_messages(msgs, 100_000)
    assert msgs == before


def test_fit_messages_drops_oldest_tool_output_first_and_keeps_pairs():
    from renovate_butler.fixer import ELIDED, KEEP_RECENT_TOOL_RESULTS, estimate_tokens, fit_messages

    msgs = _history(12, 3000)
    budget = estimate_tokens(msgs) * 6 // 10  # reachable by dropping only the oldest results
    assert fit_messages(msgs, budget)
    assert estimate_tokens(msgs) <= budget
    tools = [m for m in msgs if m["role"] == "tool"]
    assert len(tools) == 12  # every tool call still has its result
    assert tools[0]["content"] == ELIDED
    assert all(t["content"] != ELIDED for t in tools[-KEEP_RECENT_TOOL_RESULTS:])
    assert msgs[1]["content"] == "T" * 100  # task untouched while tool output could go


def test_fit_messages_trims_middle_of_huge_task_context():
    from renovate_butler.fixer import estimate_tokens, fit_messages

    msgs = _history(0, 0, context_chars=0)
    msgs[1]["content"] = "TASK" + "x" * 300_000 + "ERROR AT END"
    assert fit_messages(msgs, 20_000)
    assert estimate_tokens(msgs) <= 20_000
    assert msgs[1]["content"].startswith("TASK") and msgs[1]["content"].endswith("ERROR AT END")
    assert "removed to fit the context window" in msgs[1]["content"]


def test_run_agent_keeps_every_request_within_budget(ws):
    from renovate_butler.fixer import estimate_tokens

    big = "z" * 30_000
    (ws.root / "big.txt").write_text(big)
    client = ScriptedClient(
        [[_call(i, "read_file", path="big.txt")] for i in range(15)]
        + [[_call(99, "finish", summary="s", explanation="e")]]
    )
    run_agent(client, "m", ws, "ctx", max_turns=20, log=lambda *_: None, context_tokens=30_000, max_output_tokens=4000)
    for kw in client.seen:
        assert kw["max_tokens"] == 4000
        assert estimate_tokens(kw["messages"], kw["tools"]) <= 26_000


def _fixer(models, model="a/m", fallback=None):
    from renovate_butler.fixer import OpenRouterFixer

    fx = OpenRouterFixer.__new__(OpenRouterFixer)
    fx.model, fx.fallback_model, fx.log, fx.max_context_tokens, fx.limits = (
        model,
        fallback,
        lambda *_: None,
        200_000,
        {},
    )
    fx.client = SimpleNamespace(models=SimpleNamespace(list=lambda: models))
    return fx


def _model(id, window=1_000_000, max_out=4096):
    return SimpleNamespace(
        id=id, context_length=window, top_provider={"max_completion_tokens": max_out}, model_extra={}
    )


def test_check_model_sizes_budget_from_openrouter():
    model = _model("a/m")
    fx = _fixer([model])
    fx.check_model()
    assert fx._limits("a/m") == (200_000, 4096)
    model.context_length = 64_000
    fx.check_model()
    assert fx._limits("a/m") == (64_000, 4096)
    fx.model = "a/missing"
    with pytest.raises(RuntimeError, match="no model"):
        fx.check_model()


def test_check_model_sizes_the_fallback_too():
    fx = _fixer([_model("a/m"), _model("a/big", window=100_000, max_out=16_000)], fallback="a/big")
    fx.check_model()
    assert fx._limits("a/big") == (100_000, 8000)


def test_check_model_drops_a_missing_fallback():
    fx = _fixer([_model("a/m")], fallback="a/gone")
    fx.check_model()
    assert (fx.model, fx.fallback_model) == ("a/m", None)


def test_check_model_uses_the_fallback_when_the_model_is_missing():
    fx = _fixer([_model("a/big")], model="a/gone", fallback="a/big")
    fx.check_model()
    assert (fx.model, fx.fallback_model) == ("a/big", None)


def _recording_fixer(fail_on=()):
    from openai import APIConnectionError

    from renovate_butler.fixer import FixResult

    fx = _fixer([], fallback="a/big")
    used = []

    def fix_with(model, usage, repo, base, branch, *rest):
        used.append(model)
        if model in fail_on:
            raise APIConnectionError(request=None)
        return FixResult(branch, True, "s", "e", usage, model)

    fx._fix_with = fix_with
    return fx, used


def test_fix_uses_the_model_until_asked_to_escalate():
    fx, used = _recording_fixer()
    assert fx.fix("o/r", "main", "b", True, "ctx", []).model == "a/m"
    assert fx.fix("o/r", "main", "b", True, "ctx", [], escalate=True).model == "a/big"
    assert used == ["a/m", "a/big"]


def test_fix_retries_on_the_fallback_when_the_model_errors():
    fx, used = _recording_fixer(fail_on={"a/m"})
    assert fx.fix("o/r", "main", "b", True, "ctx", []).model == "a/big"
    assert used == ["a/m", "a/big"]


def test_fix_raises_when_the_fallback_errors_too():
    from openai import APIError

    fx, _ = _recording_fixer(fail_on={"a/m", "a/big"})
    with pytest.raises(APIError):
        fx.fix("o/r", "main", "b", True, "ctx", [])


def test_fix_does_not_try_the_fallback_when_out_of_credits():
    from openai import APIStatusError

    fx = _fixer([], fallback="a/big")
    used = []

    def fix_with(model, *rest):
        used.append(model)
        resp = SimpleNamespace(status_code=402, request=None, headers={})
        raise APIStatusError("more credits", response=resp, body=None)

    fx._fix_with = fix_with
    with pytest.raises(APIStatusError):
        fx.fix("o/r", "main", "b", True, "ctx", [])
    assert used == ["a/m"]
