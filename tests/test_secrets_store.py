""".env 的读写（secrets_store.py）：不回显密钥、保留其余行、引号与转义能被 python-dotenv 原样读回、原子写 + 600、不留备份。"""

from __future__ import annotations

import os
import stat

import pytest
from dotenv import dotenv_values

from tickersentinel import secrets_store as st
from tickersentinel.config import Secrets
from tickersentinel.secrets_store import EnvError, EnvFile

TEMPLATE = """# 模板注释
# TICKERSENTINEL_SETTINGS=config.local/settings.yaml

SEC_EDGAR_USER_AGENT=
FINNHUB_API_KEY=oldfinnhubkey123
export ALPACA_API_KEY_ID=abc
SOMETHING_ELSE=keep me   # 不认识的键
# 注释掉的：
# OPENDART_API_KEY=
FEISHU_CHAT_ID=oc_xyz
"""


def _mode(p) -> int:
    return stat.S_IMODE(p.stat().st_mode)


@pytest.fixture
def env(tmp_path):
    p = tmp_path / ".env"
    p.write_text(TEMPLATE, encoding="utf-8")
    p.chmod(0o644)
    return p


def test_status_never_returns_secret_values(env):
    env.write_text(TEMPLATE + "ANTHROPIC_API_KEY=sk-ant-0123456789abcd\nDEEPSEEK_API_KEY=shortkey\n", encoding="utf-8")
    s = EnvFile(env).status()
    assert s["FINNHUB_API_KEY"] == {"set": True, "tail": "y123", "value": None}
    assert s["ALPACA_API_KEY_ID"] == {"set": True, "tail": None, "value": None}  # 太短：不给末 4 位
    assert s["ANTHROPIC_API_KEY"]["tail"] == "abcd" and s["ANTHROPIC_API_KEY"]["value"] is None
    assert s["DEEPSEEK_API_KEY"] == {"set": True, "tail": None, "value": None}  # 自定义的 *_API_KEY 也列、也当密钥
    assert s["FEISHU_CHAT_ID"] == {"set": True, "tail": None, "value": "oc_xyz"}  # 非密钥给值
    assert s["SEC_EDGAR_USER_AGENT"] == {"set": False, "tail": None, "value": None}
    assert s["OPENDART_API_KEY"]["set"] is False
    assert "SOMETHING_ELSE" not in s and "TELEGRAM_BOT_TOKEN" not in s
    flat = repr(s)
    assert "oldfinnhubkey123" not in flat and "sk-ant-0123456789abcd" not in flat and "shortkey" not in flat


def test_status_missing_file(tmp_path):
    s = EnvFile(tmp_path / ".env").status()
    assert set(s) == {k.name for k in st.ENV_KEYS}
    assert not any(v["set"] for v in s.values())


def test_update_preserves_other_lines(env):
    changed = EnvFile(env).update({"FINNHUB_API_KEY": "newkey", "ALPACA_API_KEY_ID": "id2", "OPENDART_API_KEY": "dart1",
                                   "FEISHU_CHAT_ID": "oc_xyz"})
    assert changed == ["FINNHUB_API_KEY", "ALPACA_API_KEY_ID", "OPENDART_API_KEY"]  # CHAT_ID 没变
    lines = env.read_text(encoding="utf-8").splitlines()
    assert lines[:4] == ["# 模板注释", "# TICKERSENTINEL_SETTINGS=config.local/settings.yaml", "", "SEC_EDGAR_USER_AGENT="]
    assert lines[4] == "FINNHUB_API_KEY=newkey"  # 原地替换
    assert lines[5] == "export ALPACA_API_KEY_ID=id2"  # export 前缀保留
    assert lines[6] == "SOMETHING_ELSE=keep me   # 不认识的键"
    assert "# OPENDART_API_KEY=" in lines  # 注释掉的模板行不动
    assert lines[-1] == "OPENDART_API_KEY=dart1"  # 追加在末尾
    vals = dotenv_values(env)
    assert vals["SOMETHING_ELSE"] == "keep me" and vals["FEISHU_CHAT_ID"] == "oc_xyz"


def test_update_permissions_and_no_leftovers(env):
    EnvFile(env).update({"FINNHUB_API_KEY": "k2"})
    assert _mode(env) == 0o600
    assert sorted(p.name for p in env.parent.iterdir()) == [".env"]  # 没有备份、没有临时文件、没有锁文件


def test_update_creates_new_file_600(tmp_path):
    p = tmp_path / "sub" / ".env"
    assert EnvFile(p).update({"FINNHUB_API_KEY": "k"}) == ["FINNHUB_API_KEY"]
    assert p.read_text(encoding="utf-8") == "FINNHUB_API_KEY=k\n"
    assert _mode(p) == 0o600


def test_update_none_clears_but_keeps_line(env):
    assert EnvFile(env).update({"FINNHUB_API_KEY": None}) == ["FINNHUB_API_KEY"]
    assert "FINNHUB_API_KEY=" in env.read_text(encoding="utf-8").splitlines()
    assert dotenv_values(env)["FINNHUB_API_KEY"] == ""
    # 文件里本来没有、又是清空：什么都不做
    before = env.read_bytes()
    assert EnvFile(env).update({"OPENAI_API_KEY": None}) == []
    assert env.read_bytes() == before


def test_unchanged_does_not_rewrite(env):
    before = env.read_bytes()
    os.chmod(env, 0o644)
    assert EnvFile(env).update({"FINNHUB_API_KEY": "oldfinnhubkey123"}) == []
    assert env.read_bytes() == before


@pytest.mark.parametrize("value", [
    "tickersentinel someone@example.com",
    "a#b # c",
    "it's \"quoted\"",
    "back\\slash\\\\",
    "dollar $HOME and $ alone",
    "  padded  ",
    "=starts=with=equals",
    "'single'",
    "中文值",
])
def test_quoting_round_trips(env, value):
    EnvFile(env).update({"SEC_EDGAR_USER_AGENT": value})
    assert dotenv_values(env)["SEC_EDGAR_USER_AGENT"] == value.strip()
    assert EnvFile(env).status()["SEC_EDGAR_USER_AGENT"]["value"] == value.strip()


@pytest.mark.parametrize("name,value,msg", [
    ("FINNHUB_API_KEY", "a\nb", "换行"),
    ("FINNHUB_API_KEY", "x${HOME}y", "${"),
    ("FEISHU_CHAT_ID", "ou_wrong", "oc_"),
    ("FEISHU_OWNER_OPEN_ID", "oc_wrong", "ou_"),
    ("TELEGRAM_BOT_TOKEN", "t", "不是可以在这里设置"),
    ("TICKERSENTINEL_SETTINGS", "x", "不是可以在这里设置"),
    ("lower_api_key", "x", "不是可以在这里设置"),
    ("BAD-NAME", "x", "不合法"),
])
def test_rejects_bad_names_and_values(env, name, value, msg):
    before = env.read_bytes()
    with pytest.raises(EnvError, match=msg.replace("$", r"\$").replace("{", r"\{")):
        EnvFile(env).update({name: value})
    assert env.read_bytes() == before


def test_custom_api_key_and_extra_keys(env):
    assert EnvFile(env).update({"DEEPSEEK_API_KEY": "dsk"}) == ["DEEPSEEK_API_KEY"]
    assert EnvFile(env).update({"TICKERSENTINEL_SETTINGS": "config.local/settings.yaml"},
                               extra_keys=("TICKERSENTINEL_SETTINGS",)) == ["TICKERSENTINEL_SETTINGS"]
    text = env.read_text(encoding="utf-8")
    assert "# TICKERSENTINEL_SETTINGS=config.local/settings.yaml\n" in text  # 注释行不动
    assert text.endswith("TICKERSENTINEL_SETTINGS=config.local/settings.yaml\n")


def test_duplicate_lines_collapse_to_one(tmp_path):
    p = tmp_path / ".env"
    p.write_text("FINNHUB_API_KEY=a\nX=1\nFINNHUB_API_KEY=b\n", encoding="utf-8")
    EnvFile(p).update({"FINNHUB_API_KEY": "c"})
    assert p.read_text(encoding="utf-8") == "FINNHUB_API_KEY=c\nX=1\n"


def test_file_without_trailing_newline(tmp_path):
    p = tmp_path / ".env"
    p.write_text("X=1", encoding="utf-8")
    EnvFile(p).update({"FINNHUB_API_KEY": "k"})
    assert p.read_text(encoding="utf-8") == "X=1\nFINNHUB_API_KEY=k\n"


def test_readback_mismatch_leaves_file(env, monkeypatch):
    monkeypatch.setattr(st, "_quote", lambda v: "'" + v)  # 故意写坏引号
    before = env.read_bytes()
    with pytest.raises(EnvError, match="读回来不一样"):
        EnvFile(env).update({"SEC_EDGAR_USER_AGENT": "a b"})
    assert env.read_bytes() == before
    assert sorted(p.name for p in env.parent.iterdir()) == [".env"]


def test_symlinked_env_updates_target(tmp_path):
    real = tmp_path / "real.env"
    real.write_text("X=1\n", encoding="utf-8")
    link = tmp_path / ".env"
    link.symlink_to(real)
    EnvFile(link).update({"FINNHUB_API_KEY": "k"})
    assert link.is_symlink() and "FINNHUB_API_KEY=k" in real.read_text(encoding="utf-8")


def test_contact_email():
    ua = st.contact_email(" someone@example.com ")
    assert ua == {"SEC_EDGAR_USER_AGENT": "tickersentinel someone@example.com",
                  "BLS_USER_AGENT": "tickersentinel someone@example.com"}
    for bad in ("", "nobody", "a@b", "a b@example.com"):
        with pytest.raises(EnvError):
            st.contact_email(bad)


def test_contact_email_of(env):
    f = EnvFile(env)
    assert st.contact_email_of(f.status()) is None
    f.update({"BLS_USER_AGENT": "myproject (bls@example.org)"})
    assert st.contact_email_of(f.status()) == "bls@example.org"
    f.update(st.contact_email("me@example.com"))
    assert st.contact_email_of(f.status()) == "me@example.com"


def test_api_key_env_for():
    assert st.api_key_env_for("deepseek") == "DEEPSEEK_API_KEY"
    assert st.api_key_env_for("my-router.ai") == "MY_ROUTER_AI_API_KEY"
    assert st.api_key_env_for("1x") == "LLM_1X_API_KEY"
    assert st.api_key_env_for("中文") == "LLM_API_KEY"
    for name in ("deepseek", "my-router.ai", "1x", "中文"):
        assert st.CUSTOM_KEY_RE.match(st.api_key_env_for(name))


def test_apply_to_process_updates_secrets_in_place(settings, monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", "old")
    monkeypatch.delenv("OPENDART_API_KEY", raising=False)
    settings.secrets = Secrets.from_env()
    obj = settings.secrets
    held = settings.secrets  # 模拟构造时存了引用的模块
    st.apply_to_process({"FINNHUB_API_KEY": None, "OPENDART_API_KEY": "dart"}, settings)
    assert "FINNHUB_API_KEY" not in os.environ and os.environ["OPENDART_API_KEY"] == "dart"
    assert settings.secrets is obj
    assert held.get("opendart_api_key") == "dart" and held.get("finnhub_api_key") is None


def test_worktree_set_env_line_uses_store(tmp_path):
    from tickersentinel.worktree import _set_env_line

    p = tmp_path / ".env"
    p.write_text("FINNHUB_API_KEY=k\nTICKERSENTINEL_SETTINGS=config/settings.yaml\n", encoding="utf-8")
    p.chmod(0o644)
    _set_env_line(p, "TICKERSENTINEL_SETTINGS", "config.local/settings.yaml")
    assert p.read_text(encoding="utf-8") == "FINNHUB_API_KEY=k\nTICKERSENTINEL_SETTINGS=config.local/settings.yaml\n"
    assert _mode(p) == 0o600
    q = tmp_path / "new" / ".env"
    q.parent.mkdir()
    _set_env_line(q, "TICKERSENTINEL_SETTINGS", "config.local/settings.yaml")
    assert q.read_text(encoding="utf-8") == "TICKERSENTINEL_SETTINGS=config.local/settings.yaml\n" and _mode(q) == 0o600


def test_env_keys_metadata():
    names = [k.name for k in st.ENV_KEYS]
    assert len(names) == len(set(names)) == 12
    assert not any(n.startswith("TELEGRAM") for n in names)
    nonsecret = {k.name for k in st.ENV_KEYS if not k.secret}
    assert nonsecret == {"SEC_EDGAR_USER_AGENT", "BLS_USER_AGENT", "FEISHU_CHAT_ID", "FEISHU_OWNER_OPEN_ID"}
    # 每个键都对应 config.Secrets 的一个字段（进程内生效靠 Secrets.from_env）
    assert {n.lower() for n in names} <= set(Secrets.model_fields)
    for k in st.ENV_KEYS:
        assert k.label and k.group in ("contact", "llm", "sources", "notify")
        if k.secret:
            assert k.link.startswith("https://"), k.name


def test_update_keeps_blank_lines_and_inline_comments(tmp_path):
    """python-dotenv 把键前面的空行算进这个 binding：替换时空行、缩进、export、行尾注释都要留下，只换值。"""
    p = tmp_path / ".env"
    p.write_text("# 大模型\nFOO=bar\n\n\n# Finnhub\n\nFINNHUB_API_KEY=old\nX=1\n"
                 "OPENDART_API_KEY=   # 去 opendart 申请\n"
                 "ALPACA_API_KEY_ID=abc  # 旧注释\n"
                 "  export ALPACA_API_SECRET_KEY=\"x y\" # 引号后的注释\n"
                 "FEISHU_CHAT_ID=oc_1#不是注释\n", encoding="utf-8")
    EnvFile(p).update({"FINNHUB_API_KEY": "newnewnewnew1234", "OPENDART_API_KEY": "dart-key",
                       "ALPACA_API_KEY_ID": "k#1", "ALPACA_API_SECRET_KEY": "s3cret", "FEISHU_CHAT_ID": "oc_2"})
    assert p.read_text(encoding="utf-8") == (
        "# 大模型\nFOO=bar\n\n\n# Finnhub\n\nFINNHUB_API_KEY=newnewnewnew1234\nX=1\n"
        "OPENDART_API_KEY=dart-key   # 去 opendart 申请\n"
        "ALPACA_API_KEY_ID='k#1'  # 旧注释\n"
        "  export ALPACA_API_SECRET_KEY=s3cret # 引号后的注释\n"
        "FEISHU_CHAT_ID=oc_2\n")
    vals = dotenv_values(p)
    assert vals["ALPACA_API_KEY_ID"] == "k#1" and vals["OPENDART_API_KEY"] == "dart-key"
    EnvFile(p).update({"OPENDART_API_KEY": None, "ALPACA_API_KEY_ID": None})  # 清空也留注释
    text = p.read_text(encoding="utf-8")
    assert "OPENDART_API_KEY=   # 去 opendart 申请\n" in text and "ALPACA_API_KEY_ID=  # 旧注释\n" in text
    assert dotenv_values(p)["OPENDART_API_KEY"] == "" and dotenv_values(p)["ALPACA_API_KEY_ID"] == ""
