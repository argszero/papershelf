"""术语表条目：写入端验形状，读出端容得下坏行 —— 两半缺一不可（#52）。

为什么单独一个文件：`test_server.py` 里的计划设置用例只走「存进去、读回来」，
造出来的条目必然带全 `en`/`zh`（那是对的）。这里问的是另一件事 ——
这一列存的是 JSON，写入口不止 `PATCH /api/plans/{id}/settings` 一个
（`cli.py translate --glossary` 原样透传、库里已有的行、备份恢复后的库），
而提示词有两个必填位：`Translator._glossary_text` 拼的是 `- {en} → {zh}`。

两层判据：
  ① **写入**：`en`/`zh` 缺任一侧（或空串）的条目在写库之前就该被拒 ——
     原先 `list[dict[str, Any]]` 只验「是个字典」，实测 `[{"en": "x"}]`、`[{}]`
     全回 200 原样存；
  ② **读出**：已经躺在库里的坏行不能把整个计划打死 —— 原先裸下标 `g['en']`，
     一条缺键就让正文/表格/文献条目三条翻译路径都以 `KeyError` 失败，
     而 `conv_error` 里只留 `KeyError: 'zh'`，一个字都不提术语表。
     所以读这边与 `security._stored_time`、`shares._expiry_at` 同取向：
     一处解析，读不出就按没有。
"""

from __future__ import annotations

import pytest

GOOD = [{"en": "additive manufacturing", "zh": "增材制造", "note": "正文统一用法"}]
BAD = [
    pytest.param([{"en": "x"}], id="missing-zh"),
    pytest.param([{"zh": "甲"}], id="missing-en"),
    pytest.param([{}], id="empty-object"),
    pytest.param([{"en": "", "zh": "甲"}], id="empty-en"),
    pytest.param([{"en": "a", "zh": ""}], id="empty-zh"),
    pytest.param([{"en": "a", "zh": "甲"}, {"en": "b"}], id="second-one-broken"),
]


def _login_and_plan(client, make_user, email: str = "glossary@tsinghua.edu.cn") -> int:
    _, pw = make_user(email)
    assert client.post("/api/auth/login",
                       json={"email": email, "password": pw}).status_code == 200
    return client.post("/api/plans", json={"name": "术语表"}).json()["id"]


def _stored(settings, plan_id: int):
    from papershelf.server.db import connect, load_json

    conn = connect(settings)
    try:
        row = conn.execute("SELECT glossary FROM plan_settings WHERE plan_id=?",
                           (plan_id,)).fetchone()
    finally:
        conn.close()
    return load_json(row["glossary"], []) if row else []


# ── ① 写入：两个必填位 ────────────────────────────────────────────────────
@pytest.mark.parametrize("payload", BAD)
def test_glossary_write_rejects_entries_missing_a_side(client, settings, make_user, payload):
    """拒收发生在写库之前：422，且库里那条一个字节都没动。"""
    plan_id = _login_and_plan(client, make_user)
    assert client.patch(f"/api/plans/{plan_id}/settings",
                        json={"glossary": GOOD}).status_code == 200

    r = client.patch(f"/api/plans/{plan_id}/settings", json={"glossary": payload})
    assert r.status_code == 422, (
        f"{payload!r} 该被 422 拒收，实际 {r.status_code}：{r.text[:300]}"
    )
    assert _stored(settings, plan_id) == GOOD, (
        f"拒收必须发生在写库之前，库里成了 {_stored(settings, plan_id)!r}"
    )
    assert client.get(f"/api/plans/{plan_id}/settings").json()["glossary"] == GOOD


def test_glossary_write_stores_the_two_required_fields_and_drops_a_null_note(client, settings,
                                                                           make_user):
    """`note` 可选：没填就不落 `"note": null`，回显与落库是同一个形状。"""
    plan_id = _login_and_plan(client, make_user)

    r = client.patch(f"/api/plans/{plan_id}/settings",
                     json={"glossary": [{"en": "a", "zh": "甲", "note": None}]})
    assert r.status_code == 200
    assert r.json()["glossary"] == [{"en": "a", "zh": "甲"}]
    assert _stored(settings, plan_id) == [{"en": "a", "zh": "甲"}]
    assert client.get(f"/api/plans/{plan_id}/settings").json()["glossary"] == [
        {"en": "a", "zh": "甲"}]


def test_glossary_write_keeps_a_real_note(client, settings, make_user):
    plan_id = _login_and_plan(client, make_user)
    assert client.patch(f"/api/plans/{plan_id}/settings",
                        json={"glossary": GOOD}).status_code == 200
    assert _stored(settings, plan_id) == GOOD


def test_glossary_write_accepts_whitespace_only_like_plan_name(client, make_user):
    """`min_length=1` 与兄弟字段 `PlanName` 同款口径：`"   "` 收下 —— 这一处不改那个口径。"""
    plan_id = _login_and_plan(client, make_user)
    r = client.patch(f"/api/plans/{plan_id}/settings",
                     json={"glossary": [{"en": "   ", "zh": "甲"}]})
    assert r.status_code == 200, r.text[:300]
    assert r.json()["glossary"] == [{"en": "   ", "zh": "甲"}]


# ── ② 读出：坏行不许打死整个计划 ──────────────────────────────────────────
BROKEN_ROW = [
    {"en": "a", "zh": "甲"},      # 唯一读得出来的一条
    {"en": "orphan"},             # 缺 zh
    {"zh": "孤儿"},               # 缺 en
    {},                           # 两个都缺
    "junk",                       # 连字典都不是
    {"en": "", "zh": "空"},       # 空串
]


def _seed_broken_glossary(settings, plan_id: int, row) -> list:
    """直接写库 —— 这些形状**现在的写入口已经写不出来**，只能从外面塞。

    这正是读出端必须自己扛住的原因：修复只管以后，库里的行是修之前存进去的。
    """
    import json

    from papershelf.server.db import connect, load_json

    conn = connect(settings)
    try:
        conn.execute(
            """INSERT INTO plan_settings (plan_id, glossary) VALUES (?,?)
               ON CONFLICT(plan_id) DO UPDATE SET glossary=excluded.glossary""",
            (plan_id, json.dumps(row, ensure_ascii=False)),
        )
        conn.commit()
        stored = conn.execute("SELECT glossary FROM plan_settings WHERE plan_id=?",
                              (plan_id,)).fetchone()["glossary"]
    finally:
        conn.close()
    return load_json(stored, [])


def _translator(glossary: list):
    """按服务端同一路径造一个 Translator：`converter.py` 读的就是这一列。"""
    from papershelf.pipeline.translator import LLMConfig, Translator

    return Translator(LLMConfig(base_url="http://stub.invalid/v1", api_key="", model="stub"),
                      glossary)


def _block(type_: str, **kw):
    from papershelf.pipeline.model import Block

    return Block(id="b-0001", type=type_, **kw)


def test_glossary_read_skips_entries_it_cannot_render(client, settings, make_user):
    """坏的跳过、好的照常渲染，三条用它的提示词一条都不许抛。"""
    plan_id = _login_and_plan(client, make_user)
    glossary = _seed_broken_glossary(settings, plan_id, BROKEN_ROW)
    tr = _translator(glossary)

    text = tr._glossary_text()          # 改前：KeyError: 'zh'
    assert "a → 甲" in text
    assert "orphan" not in text and "孤儿" not in text, (
        f"渲染不出来的条目混进了提示词：{text!r}"
    )
    assert text.startswith("术语表（必须遵守）：")

    # 三条翻译路径各用一次（正文 / 表格 / 文献条目）
    body = tr._user_prompt([_block("p", en="Additive manufacturing is common.")])
    assert "a → 甲" in body
    table = tr._table_prompt(_block("table", payload={
        "caption": "Table 1", "rows": [["additive manufacturing", "12"]]}))
    assert "a → 甲" in table
    ref = tr._ref_prompt(_block("ref", en="[1] A. Smith. A title. J. 2020."))
    assert "a → 甲" in ref


def test_glossary_read_returns_nothing_when_no_entry_is_renderable(client, settings, make_user):
    """一条都读不出 ⇒ 当作没有术语表，不写一个空标题进提示词。"""
    plan_id = _login_and_plan(client, make_user)
    glossary = _seed_broken_glossary(
        settings, plan_id, [{"en": "orphan"}, {}, "junk", {"zh": "孤儿"}])
    assert _translator(glossary)._glossary_text() == ""
