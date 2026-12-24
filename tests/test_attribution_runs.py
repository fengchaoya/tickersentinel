"""归因的输入和原始输出另存（attribution_runs，2026-12-23）：当时取到的全部新闻（带候选编号）、新闻源报错、提示词、模型、原样输出。
研究用（决策 7）：alerts 里只有排版后的归因，证据里的“#n”指向的候选列表以前用完就丢了。全部离线。"""

import json
import sqlite3
from datetime import timedelta

from tickersentinel.agents.attribution import Attributor
from tickersentinel.jobs import export as ex
from tickersentinel.llm.client import LLMClient
from tickersentinel.models import NewsItem
from tickersentinel.news.hub import NewsHub
from tickersentinel.sources.base import NewsSource, SourceError
from tickersentinel.storage import Storage

from conftest import FakeNewsSource, at, build_market, utc
from test_attribution import no_ref_alert
from test_merge import crash
from test_pipeline import fake_llm, make_monitor, no_llm

TS = utc(2026, 10, 9, 15, 0)
GOOD = '{"summary": "评级下调", "driver": "个股", "causes": [{"cause": "下调评级", "confidence": "高", "evidence": ["#1"]}]}'


class Broken(NewsSource):
    name = "broken"

    async def fetch(self, q):
        raise SourceError("down")


TITLES = ["Micron cut to Sell at Example Securities", "Memory spot prices slide again", "Chip stocks fall after export rule",
          "Analyst sees NAND glut into 2027", "Fund trims position in storage makers"]


def news(n: int) -> list[NewsItem]:  # 标题互不相似（去重按标题相似度）
    return [NewsItem(TITLES[i], f"https://news.example/{i}", TS - timedelta(minutes=5 * (i + 1)), source="Wire",
                     provider="fake", symbols=("MU",)) for i in range(n)]


def attributor(settings, items, llm, extra=()) -> Attributor:
    return Attributor(settings, NewsHub([FakeNewsSource(items), *extra], settings.universe), llm)


async def test_run_record_keeps_all_news_numbered_as_in_prompt(settings):
    settings.attribution.max_candidates = 3
    llm = fake_llm(settings, GOOD)
    res = await attributor(settings, news(5), llm, extra=[Broken()]).explain(no_ref_alert(TS))
    rec = res.run_record()
    assert rec["status"] == "ok" and rec["provider"] == "fake" and rec["output"] == GOOD
    items = json.loads(rec["news_json"])
    assert len(items) == 5  # 取到的全部，不只是候选
    numbered = [it for it in items if it["n"] is not None]
    assert [it["n"] for it in numbered] == [1, 2, 3] and [it["n"] for it in items[3:]] == [None, None]
    for it in numbered:  # 编号和提示词里的 #n 是同一条
        assert f"#{it['n']} [" in rec["prompt"] and it["title"] in rec["prompt"].split(f"#{it['n']} [")[1].splitlines()[0]
    assert json.loads(rec["news_errors"]) == {"broken": "SourceError: down"}  # 这一次自己的报错，不读共用的 last_errors
    assert rec["system_prompt"] and rec["created_at"] <= rec["finished_at"] and rec["news_start"] < rec["news_end"]
    assert rec["app_version"]


async def test_without_model_the_news_are_still_recorded(settings):
    res = await attributor(settings, news(2), LLMClient(settings.llm, providers={})).explain(no_ref_alert(TS))
    rec = res.run_record()
    assert rec["status"] == "no_llm" and rec["provider"] is None and rec["prompt"] is None
    assert [it["n"] for it in json.loads(rec["news_json"])] == [1, 2]


async def test_model_failure_keeps_the_prompt(settings):
    llm = fake_llm(settings, GOOD)

    async def fail(**kw):
        raise RuntimeError("boom")

    llm.providers["fake"].complete = fail
    rec = (await attributor(settings, news(1), llm).explain(no_ref_alert(TS))).run_record()
    assert rec["status"] == "llm_failed" and "boom" in rec["error"] and "#1 [" in rec["prompt"] and rec["output"] is None


async def test_non_json_answer_is_marked(settings):
    rec = (await attributor(settings, news(1), fake_llm(settings, "随便说说")).explain(no_ref_alert(TS))).run_record()
    assert rec["status"] == "not_json" and rec["output"] == "随便说说"


async def test_merged_push_stores_one_run_for_all_alerts(calendar, settings):
    settings.monitor.price.day_pct = [8.0, 12.0]
    m = build_market(calendar, shocks=crash(("MU", "SNDK", "SKHY"), 120))
    mon, storage, notifier = make_monitor(settings, calendar, m, no_llm(settings))
    alerts = await mon.tick(now=at(m.target, 125))
    await mon.drain()
    runs = storage.conn.execute("SELECT * FROM attribution_runs").fetchall()
    assert len(runs) == 1 and runs[0]["status"] == "no_llm"
    ids = json.loads(runs[0]["alert_ids"])
    assert sorted(ids) == sorted(a.id for a in alerts)
    assert all(len(storage.attribution_runs_for(a.id)) == 1 for a in alerts)
    assert storage.attribution_runs_for(9999) == []


async def test_saving_the_run_cannot_break_the_push(calendar, settings, monkeypatch):
    settings.monitor.price.day_pct = [8.0, 12.0]
    m = build_market(calendar, shocks=crash(("MU",), 120))
    mon, storage, notifier = make_monitor(settings, calendar, m, no_llm(settings))

    def boom(*a, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(storage, "save_attribution_run", boom)
    await mon.tick(now=at(m.target, 125))
    await mon.drain()
    assert [msg.kind for _, msg in notifier.sent] == ["alert", "attribution"]  # 归因照样推、照样写进 alerts
    assert storage.conn.execute("SELECT attribution_text FROM alerts").fetchone()[0]


def test_old_database_gets_the_runs_table(tmp_path, settings):
    import pandas as pd

    path = tmp_path / "old.sqlite3"
    sqlite3.connect(path).execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)").connection.commit()
    # 旧库还没有这张表、库不存在：导出带列名的空表，写成 CSV 读得回来
    for db in (path, tmp_path / "missing.sqlite3"):
        empty = ex.main_table(db, "attributions")
        assert empty.empty and {"alert_ids", "news_json", "prompt"} <= set(empty.columns)
        out = ex.write_table(empty, tmp_path / "out" / "attributions.csv", "attributions", settings, {})
        assert list(pd.read_csv(out).columns) == list(empty.columns)
    st = Storage(path)
    rid = st.save_attribution_run([3, 4], {"status": "no_llm", "news_json": "[]"})
    assert st.attribution_runs_for(4)[0]["id"] == rid and st.attribution_runs_for(4)[0]["created_at"]
    st.close()
    df = ex.main_table(path, "attributions")
    assert list(df["alert_ids"]) == ["[3, 4]"] and "news_json" in df.columns


def test_briefs_can_be_exported(tmp_path):
    path = tmp_path / "main.sqlite3"
    st = Storage(path)
    st.conn.execute("INSERT INTO briefs (kind, created_at, title, body) VALUES ('close', '2026-12-01T21:00:00+00:00', 't', 'b')")
    st.conn.commit()
    st.close()
    df = ex.main_table(path, "briefs")
    assert list(df["kind"]) == ["close"] and list(df["body"]) == ["b"]


def test_preview_copy_leaves_the_runs_out(tmp_path):
    path = tmp_path / "main.sqlite3"
    st = Storage(path)
    st.save_attribution_run([1], {"status": "ok", "news_json": "[]", "prompt": "x" * 10000})
    st.conn.execute("INSERT INTO briefs (kind, created_at, title, body) VALUES ('close', '2026-12-01T21:00:00+00:00', 't', 'b')")
    st.conn.commit()
    st.close()
    copy = Storage.in_memory_copy(path)
    assert copy.conn.execute("SELECT COUNT(*) FROM attribution_runs").fetchone()[0] == 0  # 预览用不到，省内存
    assert copy.conn.execute("SELECT COUNT(*) FROM briefs").fetchone()[0] == 1  # 其余照拷
    copy.save_attribution_run([2], {"status": "no_llm"})  # 预览里照常能写（写进内存）
    assert Storage(path).conn.execute("SELECT COUNT(*) FROM attribution_runs").fetchone()[0] == 1  # 正式库不动
