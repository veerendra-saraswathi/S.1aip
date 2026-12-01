import json

from conftest import REPO
from s1aip.cli import main


def run(tmp_path, *args):
    return main(["--trace", str(tmp_path / "t.jsonl"), "--prompts", str(REPO / "prompts"), *args])


def test_ask_show_verify_head(tmp_path, capsys):
    assert run(tmp_path, "ask", "--backend", "fake", "--user", "asha", "Is D-7 airworthy?") == 0
    out, err = capsys.readouterr()
    assert "fake model's answer" in out
    assert "prompt fleet-qa@1" in err and "seq 1" in err

    assert run(tmp_path, "trace", "show", "last") == 0
    rec = json.loads(capsys.readouterr().out)
    assert rec["subject"]["name"] == "asha" and rec["request"]["question"] == "Is D-7 airworthy?"

    assert run(tmp_path, "trace", "show", rec["trace_id"]) == 0
    capsys.readouterr()

    assert run(tmp_path, "trace", "verify") == 0
    assert capsys.readouterr().out.startswith(f"ok: 1 records, head {rec['hash']}")

    assert run(tmp_path, "trace", "head") == 0
    assert capsys.readouterr().out.strip() == rec["hash"]


def test_verify_fails_on_tamper(tmp_path, capsys):
    run(tmp_path, "ask", "--backend", "fake", "q")
    path = tmp_path / "t.jsonl"
    path.write_text(path.read_text().replace("fake model", "real model"))
    capsys.readouterr()
    assert run(tmp_path, "trace", "verify") == 1
    assert "BROKEN at line 1" in capsys.readouterr().err
    assert run(tmp_path, "trace", "head") == 1


def test_unknown_prompt_exits_2(tmp_path, capsys):
    assert run(tmp_path, "ask", "--backend", "fake", "--prompt", "nope", "q") == 2
    assert "no prompt" in capsys.readouterr().err


def test_show_missing_trace(tmp_path, capsys):
    assert run(tmp_path, "trace", "show", "last") == 1


def test_prompts_lists_shipped(tmp_path, capsys):
    assert run(tmp_path, "prompts") == 0
    assert "fleet-qa@1" in capsys.readouterr().out


def test_propose_needs_a_person(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("S1AIP_TOKEN", raising=False)
    assert run(tmp_path, "ask", "--backend", "fake", "--propose", "q") == 2
    assert "--propose needs a person" in capsys.readouterr().err


def test_propose_with_a_raw_token_needs_the_exchange_secret(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("S1AIP_EXCHANGE_SECRET", raising=False)
    assert run(tmp_path, "ask", "--backend", "fake", "--propose", "--token", "t", "q") == 2
    assert "S1AIP_EXCHANGE_SECRET" in capsys.readouterr().err
