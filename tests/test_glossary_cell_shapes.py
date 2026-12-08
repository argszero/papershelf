"""`plan_settings.glossary` 整格读不出时，五处读法必须给**同一个答案**（#54）。

为什么单独一个文件：`test_glossary_entry_shape.py` 问的是**条目** —— 能解析的 JSON 里
`en`/`zh` 缺位，那一层 #53 已经修好。这里问的是更前面的一层：那一格**根本不是 JSON**。
这个形状写入口写不出来（`dump_json` 落库、`GlossaryEntry` 在写库前就 422），只能从
备份恢复或手工改库里遇到 —— 正是那一列自己的测试文件点名过的两种来路。

判据是「同一格、五个读法、同一个答案」：

  ① 计划设置接口答 `[]`（本来就对，钉住它别退回去）；
  ② 转换 ③ **不再中止**（原先裸 `json.loads` 抛 `JSONDecodeError`，而 ①c/②/②b
     已经花过钱，`conv_error` 里只有一句 JSON 报错，一个字不提术语表）；
  ③「重建参考文献」与 ④「重建小字注区」（经 `refsfix._make_translator`）不再抛；
  ⑤ 好术语表照旧进得了翻译器 —— 修的是「读不出」，不是「一律读空」。

②的写法：把解析/公式/元数据/翻译四件都换成替身，走真的 `POST /papers/{id}/convert`。
真 `validate` 与真 `render_block` 保留（它们不该因为术语表而变）。
"""

from __future__ import annotations

import pytest

BROKEN_CELL = "{not json"
GOOD = [{"en": "additive manufacturing", "zh": "增材制造", "note": "正文统一用法"}]

EMAIL = "glossary-cell@tsinghua.edu.cn"


# ── 夹具 ────────────────────────────────────────────────────────────────
def _login(client, make_user) -> None:
    _, pw = make_user(EMAIL)
    r = client.post("/api/auth/login", json={"email": EMAIL, "password": pw})
    assert r.status_code == 200, r.text


def _seed(settings, client, make_user, *, glossary: str | None) -> tuple[int, int]:
    """一个计划 + 一篇 PDF 存在的文献行，`glossary` 非 None 时**直接写库**。

    ⚠️ 必须 `conn.commit()`：`sqlite3` 默认开隐式事务，`close()` 会回滚，
    接口随即 404「文献不存在」。

    `glossary=None` ⇒ 不建 `plan_settings` 行（「这一格都不存在」也是同一个答案）。
    """
    from papershelf.server.db import connect, utcnow

    _login(client, make_user)
    conn = connect(settings)
    try:
        uid = conn.execute("SELECT id FROM users WHERE email=?", (EMAIL,)).fetchone()["id"]
        plan_id = conn.execute(
            "INSERT INTO plans (user_id,name,created_at,updated_at) VALUES (?,?,?,?)",
            (uid, "p", utcnow(), utcnow())).lastrowid
        pdf = settings.data_dir / f"seed-{plan_id}.pdf"
        pdf.write_bytes(b"%PDF-1.4 seeded")          # 只需存在：`parse_pdf` 是替身
        paper_id = conn.execute(
            """INSERT INTO papers (plan_id,title,source,status,conv_state,pdf_path,
                                   created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (plan_id, "seed", "upload", "unread", "queued", str(pdf),
             utcnow(), utcnow())).lastrowid
        if glossary is not None:
            conn.execute("INSERT INTO plan_settings (plan_id, glossary) VALUES (?,?)",
                         (plan_id, glossary))
        conn.commit()
    finally:
        conn.close()
    return int(plan_id), int(paper_id)


def _stub_pipeline(monkeypatch, *, captured: list):
    """替掉解析 / 公式 / 元数据 / 翻译；`captured` 收下每次造翻译器时拿到的术语表。"""
    from papershelf.pipeline.model import Block as PBlock
    from papershelf.pipeline.model import Doc as PDoc
    from papershelf.server import converter as cv

    doc = PDoc(meta={"pages": 1}, blocks=[
        PBlock(id="b-0001", type="p",
               en="A long enough English paragraph for translation.")])

    class _FakeLz:
        tokens_used = 0

        def __init__(self, cfg):
            pass

        def latexize(self, blocks, **kw):
            return {"blocks": 0, "chunks": 0, "retried": 0, "failed": 0, "done": 0}

    class _FakeMx:
        tokens_used = 0

        def __init__(self, cfg):
            pass

        def extract(self, blocks, **kw):
            return {"title_en": "Seeded Title"}

    class _FakeTr:
        tokens_used = 0
        needs_review: list[str] = []

        def __init__(self, cfg, glossary):
            captured.append(glossary)            # 这一行就是被测的那个参数

        @staticmethod
        def ordered(blocks):
            return list(blocks)

        def translate_blocks(self, blocks, **kw):
            return ["中文译文。" for _ in self.ordered(blocks)]

    monkeypatch.setattr(cv, "parse_pdf", lambda *a, **k: doc)
    monkeypatch.setattr(cv, "Latexizer", _FakeLz)
    monkeypatch.setattr(cv, "MetadataExtractor", _FakeMx)
    monkeypatch.setattr(cv, "Translator", _FakeTr)


def _ready(settings) -> None:
    """能过 `_run` 的前置检查，但永远不会真联网（四件管线都被替身接管）。"""
    settings.proofread = False
    settings.llm_base_url = "https://example.invalid/v1"
    settings.llm_api_key = "test-key"


def _state(settings, paper_id: int) -> dict:
    from papershelf.server.db import connect

    conn = connect(settings)
    try:
        return dict(conn.execute(
            "SELECT conv_state, conv_error FROM papers WHERE id=?", (paper_id,)).fetchone())
    finally:
        conn.close()


# ── ① 一个读法 ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("cell", [
    pytest.param(None, id="no-row"),
    pytest.param("", id="empty-cell"),
    pytest.param(BROKEN_CELL, id="not-json"),
    pytest.param('{"en": "a", "zh": "甲"}', id="object-not-list"),
    pytest.param("3", id="number"),
])
def test_the_reader_answers_absent_for_a_cell_it_cannot_use(settings, client, make_user, cell):
    """五种「用不了」的格子都答 `[]` —— 不抛，也不返回一个非列表。"""
    from papershelf.server.db import connect
    from papershelf.server.repo import plan_glossary

    plan_id, _ = _seed(settings, client, make_user, glossary=cell)
    conn = connect(settings)
    try:
        assert plan_glossary(conn, plan_id) == [], (
            f"{cell!r} 该按「没有术语表」处理，实际 {plan_glossary(conn, plan_id)!r}")
    finally:
        conn.close()


def test_the_reader_returns_a_readable_glossary_unchanged(settings, client, make_user):
    """修的是「读不出」，不是「一律读空」。"""
    import json

    from papershelf.server.db import connect
    from papershelf.server.repo import plan_glossary

    plan_id, _ = _seed(settings, client, make_user, glossary=json.dumps(GOOD, ensure_ascii=False))
    conn = connect(settings)
    try:
        assert plan_glossary(conn, plan_id) == GOOD
    finally:
        conn.close()


# ── ①（续）计划设置接口 ──────────────────────────────────────────────────
def test_the_settings_endpoint_reports_an_empty_glossary(settings, client, make_user):
    plan_id, _ = _seed(settings, client, make_user, glossary=BROKEN_CELL)
    r = client.get(f"/api/plans/{plan_id}/settings")
    assert r.status_code == 200, r.text
    assert r.json()["glossary"] == []


# ── ② 转换 ③：不再中止，且拿到的是空表 ──────────────────────────────────
# ⚠️ 夹具顺序是**承重的**：`client` 会 `get_settings(refresh=True)` 重建那份单例，
#    而 `convert_paper` 用的是重建之后的对象。`settings` 若写在前面，它拿到的是被丢弃的
#    旧实例，`_ready()` 改的也就是旧实例 ⇒ 转换会停在「未配置 LLM」，根本走不到 ③。
def test_the_conversion_no_longer_aborts_on_an_unreadable_cell(
        client, settings, make_user, monkeypatch):
    """改前：`failed` + `JSONDecodeError`（`conv_error` 一个字不提术语表）。

    这是这一列最贵的那条路 —— ③ 之前 ①c 校对、② 公式、②b 元数据都已经花过钱。
    """
    captured: list = []
    _ready(settings)
    _stub_pipeline(monkeypatch, captured=captured)
    _, paper_id = _seed(settings, client, make_user, glossary=BROKEN_CELL)

    assert client.post(f"/api/papers/{paper_id}/convert").status_code == 202

    st = _state(settings, paper_id)
    assert st["conv_state"] == "done", (
        f"一格读不出的术语表不该中止整篇转换：{st['conv_state']} / {st['conv_error']}")
    assert captured == [[]], (
        f"翻译器该拿到空术语表（读不出 = 没有），实际拿到 {captured!r}")


def test_the_conversion_still_hands_a_readable_glossary_to_the_translator(
        client, settings, make_user, monkeypatch):
    """好术语表必须原样到 ③ 手里 —— 否则这条修法把功能修没了。"""
    import json

    captured: list = []
    _ready(settings)
    _stub_pipeline(monkeypatch, captured=captured)
    _, paper_id = _seed(settings, client, make_user,
                        glossary=json.dumps(GOOD, ensure_ascii=False))

    assert client.post(f"/api/papers/{paper_id}/convert").status_code == 202

    st = _state(settings, paper_id)
    assert st["conv_state"] == "done", st["conv_error"]
    assert captured == [GOOD], f"术语表没送到 ③：{captured!r}"


# ── ③④ 两条重建路径 ──────────────────────────────────────────────────────
def test_both_rebuild_paths_survive_an_unreadable_cell(settings, client, make_user, monkeypatch):
    """「重建参考文献」与「重建小字注区」共用 `_make_translator`；改前它在这里抛。"""
    from papershelf.server.db import connect
    from papershelf.server.notesfix import _plan_translator
    from papershelf.server.refsfix import _make_translator

    monkeypatch.setenv("PAPERSHELF_LLM_BASE_URL", "https://stub.invalid/v1")
    monkeypatch.setenv("PAPERSHELF_LLM_API_KEY", "stub-key")
    _, paper_id = _seed(settings, client, make_user, glossary=BROKEN_CELL)

    conn = connect(settings)
    try:
        tr = _make_translator(conn, paper_id)
    finally:
        conn.close()

    assert tr is not None, "配了 key 就该造出翻译器（`None` 是「没配 LLM」的意思）"
    assert tr.glossary == [], f"读不出的格子该是空表，实际 {tr.glossary!r}"
    # ④ 是同一个工厂 —— 这一句钉住「改一处两条路都好」
    assert _plan_translator is _make_translator
