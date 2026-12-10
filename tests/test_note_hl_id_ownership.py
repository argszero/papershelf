"""笔记的 `hl_id` 必须落在**这篇文献**里；擦掉划痕只解绑**同一篇**的笔记。

`notes.hl_id` 是"这条笔记写在哪道划痕上"（㉛，`docs/design.md:152`），它是个**行 id**，
不是一段可以算错的坐标 —— 与 `(lang, start, end)` 那种"算错了也不该让保存失败"的锚点
（`NoteIn` 的注释）不是一回事。划痕的另外两个入口（`PATCH` / `DELETE /api/highlights/{id}`）
都是先把 id 解析成 `paper_id` 再 `require_paper`；`POST /api/papers/{id}/notes` 是这条链上
唯一不解析就落库的一处。

两个后果，各由一处缺的判据撑着：

  ① **写得进去**：别人那篇（或自己另一篇）的划痕 id 直接落进 `notes.hl_id`。前端永远只
     发本篇划痕列表里的 id（`web/src/api.ts:153`），所以走到这里的只有手写请求。
  ② **擦得到**：解绑划痕的那句话在**四处**都是 `UPDATE notes SET hl_id=NULL WHERE hl_id=?`
     —— 不带 `paper_id`：`repo.delete_highlight`（擦掉）、`repo.insert_highlight`（被更宽的
     划痕整段盖住）、`blockops.remap_block_anchors`（编辑块后映射不了）、`blockops.delete_block`
     （删块时划痕随块收走）。于是 A 擦掉**自己**那道划痕，会写到 B 那行笔记上（只清这一列，
     内容不动）。四处选划痕的查询本来就是按篇的，只有这一句解绑没带篇。

②那几条路在①修好之后 API 已经造不出来，但改前落库的行还在（备份恢复、老库、别的写入口），
所以两条判据都要各自钉住：①管"进不来"，②管"进来了也只影响本篇"。
"""

from __future__ import annotations

import pytest

from papershelf.pipeline.model import Block, Doc

EN = "Safety is important. It is also hard."
ZH = "安全性很重要。它也难。"


# ── 夹具 ────────────────────────────────────────────────────────────────


def _login(client, email: str, password: str) -> None:
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text


def _seed(settings, plan_id: int, title: str = "测试文献") -> int:
    """一篇两块的小文献：一个标题 + 一个正文段（只有正文段可划）。"""
    from papershelf.server.db import connect
    from papershelf.server.repo import save_doc

    conn = connect(settings)
    try:
        cur = conn.execute(
            """INSERT INTO papers (plan_id,title,source,status,status_at,conv_state,created_at,updated_at)
               VALUES (?,?,?,?,?,?,datetime('now'),datetime('now'))""",
            (plan_id, title, "upload", "reading", "2026-01-01T00:00:00+00:00", "done"),
        )
        pid = int(cur.lastrowid)
        conn.commit()
        save_doc(conn, pid, Doc(meta={"title_zh": title}, blocks=[
            Block(id="b-0001", type="h2", en="I. Introduction", zh="I. 引言", zh_source="mt"),
            Block(id="b-0002", type="p", en=EN, zh=ZH, zh_source="mt"),
        ]))
        return pid
    finally:
        conn.close()


def _mark(client, paper_id: int, start: int = 0, end: int = 6) -> dict:
    r = client.post(f"/api/papers/{paper_id}/highlights",
                    json={"block_id": "b-0002", "lang": "en",
                          "start": start, "end": end, "color": "amber"})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture()
def tenants(client, settings, make_user):
    """两个租户：A 一个计划两篇文献，B 一个计划一篇。返回 {paper_id, email, pw}。

    ⚠️ 签名里 `client` 必须在 `settings` 之前：`client` 会
    `get_settings(refresh=True)` 重建单例，反过来的话 `settings` 拿到的是被丢掉的那个实例。
    """
    a_creds = make_user("hl-owner-a@tsinghua.edu.cn")
    b_creds = make_user("hl-owner-b@tsinghua.edu.cn")

    _login(client, *a_creds)
    a_plan = client.post("/api/plans", json={"name": "A 的精读"}).json()["id"]
    a_first = _seed(settings, a_plan, "A 的第一篇")
    a_second = _seed(settings, a_plan, "A 的第二篇")

    _login(client, *b_creds)
    b_plan = client.post("/api/plans", json={"name": "B 的精读"}).json()["id"]
    b_first = _seed(settings, b_plan, "B 的第一篇")

    return {
        "a": {"email": a_creds[0], "pw": a_creds[1], "pid": a_first, "other": a_second},
        "b": {"email": b_creds[0], "pw": b_creds[1], "pid": b_first},
    }


def _count_notes(settings, paper_id: int) -> int:
    from papershelf.server.db import connect

    conn = connect(settings)
    try:
        row = conn.execute("SELECT COUNT(*) AS n FROM notes WHERE paper_id=?", (paper_id,)).fetchone()
        return int(row["n"])
    finally:
        conn.close()


def _plant_note(settings, paper_id: int, hl_id: int) -> int:
    """直接落库造一行"改前用 API 就能写出来"的笔记（绕开已修好的入口）。"""
    from papershelf.server.db import connect, utcnow

    conn = connect(settings)
    try:
        cur = conn.execute(
            "INSERT INTO notes (paper_id, block_id, content, created_at, quote, lang, start, end, hl_id)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (paper_id, "b-0002", "改前落库的笔记", utcnow(),
             "Safety", "en", 0, 6, hl_id),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _hl_id_of(settings, note_id: int) -> int | None:
    from papershelf.server.db import connect

    conn = connect(settings)
    try:
        row = conn.execute("SELECT hl_id FROM notes WHERE id=?", (note_id,)).fetchone()
        return None if row is None else row["hl_id"]
    finally:
        conn.close()


# ── ① 进不来：跨篇的 hl_id 一律 404 ─────────────────────────────────────


def test_note_cannot_reference_another_tenants_highlight(client, settings, tenants):
    """B 把笔记的 `hl_id` 填成 A 那道划痕 ⇒ 404，且一行笔记都不许落库。"""
    _login(client, tenants["a"]["email"], tenants["a"]["pw"])
    foreign = _mark(client, tenants["a"]["pid"])

    _login(client, tenants["b"]["email"], tenants["b"]["pw"])
    before = _count_notes(settings, tenants["b"]["pid"])
    r = client.post(f"/api/papers/{tenants['b']['pid']}/notes",
                    json={"content": "借一道别人那篇的划痕", "block_id": "b-0002",
                          "lang": "en", "start": 0, "end": 6, "hl_id": foreign["id"]})

    assert r.status_code == 404, f"跨租户的 hl_id 被收下了：{r.status_code} {r.text}"
    assert _count_notes(settings, tenants["b"]["pid"]) == before


def test_note_cannot_reference_a_highlight_from_the_same_users_other_paper(client, settings, tenants):
    """同一个人、另一篇的划痕也不认 —— 判据是"这篇"，不是"这个人"。"""
    _login(client, tenants["a"]["email"], tenants["a"]["pw"])
    other = _mark(client, tenants["a"]["other"])

    r = client.post(f"/api/papers/{tenants['a']['pid']}/notes",
                    json={"content": "指着另一篇的划痕", "block_id": "b-0002",
                          "lang": "en", "start": 0, "end": 6, "hl_id": other["id"]})

    assert r.status_code == 404, f"跨篇的 hl_id 被收下了：{r.status_code} {r.text}"
    assert other["id"] is not None


def test_note_cannot_reference_a_highlight_that_does_not_exist(client, settings, tenants):
    """不存在的 id 与"别人的 id"回同一个答案，否则就是一个能问出"有没有这一行"的预言机。"""
    _login(client, tenants["b"]["email"], tenants["b"]["pw"])
    before = _count_notes(settings, tenants["b"]["pid"])
    r = client.post(f"/api/papers/{tenants['b']['pid']}/notes",
                    json={"content": "指着空气", "block_id": "b-0002",
                          "lang": "en", "start": 0, "end": 6, "hl_id": 999999})

    assert r.status_code == 404, r.text
    assert _count_notes(settings, tenants["b"]["pid"]) == before


def test_note_may_still_reference_its_own_papers_highlight(client, settings, tenants):
    """正常路径不许被上面三条挡住：本篇的划痕照收，并且擦掉它时笔记跟着解绑。"""
    _login(client, tenants["b"]["email"], tenants["b"]["pw"])
    hl = _mark(client, tenants["b"]["pid"], start=0, end=6)
    r = client.post(f"/api/papers/{tenants['b']['pid']}/notes",
                    json={"content": "正常写在划痕上", "block_id": "b-0002",
                          "lang": "en", "start": 0, "end": 6, "hl_id": hl["id"]})
    assert r.status_code == 201, r.text
    note = r.json()
    assert note["hl_id"] == hl["id"]

    assert client.delete(f"/api/highlights/{hl['id']}").status_code == 200
    rows = client.get(f"/api/papers/{tenants['b']['pid']}/notes").json()
    assert [x["hl_id"] for x in rows] == [None]
    assert rows[0]["content"] == "正常写在划痕上"      # 擦荧光笔 ≠ 撕批注


# ── ② 擦得到：解绑只写在**同一篇**里 ────────────────────────────────────


def test_erasing_a_highlight_leaves_another_tenants_note_alone(client, settings, tenants):
    """改前落库的那一行还在：A 擦自己那道划痕，不许动 B 的笔记。"""
    _login(client, tenants["a"]["email"], tenants["a"]["pw"])
    foreign = _mark(client, tenants["a"]["pid"])
    planted = _plant_note(settings, tenants["b"]["pid"], foreign["id"])
    assert _hl_id_of(settings, planted) == foreign["id"]

    assert client.delete(f"/api/highlights/{foreign['id']}").status_code == 200

    assert _hl_id_of(settings, planted) == foreign["id"], \
        "A 擦划痕写到了 B 的笔记上（跨租户的写）"


def test_clipping_a_highlight_leaves_another_papers_note_alone(client, settings, tenants):
    """`insert_highlight` 的裁切支同样只解绑本篇 —— 整段被盖住那条路。"""
    _login(client, tenants["a"]["email"], tenants["a"]["pw"])
    older = _mark(client, tenants["a"]["pid"], start=0, end=10)
    planted = _plant_note(settings, tenants["a"]["other"], older["id"])

    # 更宽的一道整段盖住旧的（0–10 落到 0–20 里面）⇒ 旧那道被删
    # ⚠️ 不比较两道的 id：整段被盖掉是"先删后插"，SQLite 会把刚空出来的 rowid 发给新的那道
    #    （`repo.insert_highlight` 的注释说的就是这个）。这里要钉的是"解绑别写到别的篇去"。
    _mark(client, tenants["a"]["pid"], start=0, end=20)

    assert _hl_id_of(settings, planted) == older["id"], \
        "盖掉划痕时写到了另一篇的笔记上"


def test_erasing_a_highlight_still_unbinds_a_note_of_the_same_paper(client, settings, tenants):
    """同一篇里的解绑必须照旧生效（别把②修成"一律不解绑"）。"""
    _login(client, tenants["a"]["email"], tenants["a"]["pw"])
    hl = _mark(client, tenants["a"]["pid"])
    planted = _plant_note(settings, tenants["a"]["pid"], hl["id"])

    assert client.delete(f"/api/highlights/{hl['id']}").status_code == 200
    assert _hl_id_of(settings, planted) is None


# ── ② 的三条同款：手工修订块（㊼）删划痕时也只解绑本篇 ──────────────────


def _edit_en(settings, paper_id: int, block_id: str, en: str):
    """把一块原文整段改掉 ⇒ 它上面的划痕映射不了 ⇒ 删划痕 + 解绑笔记。"""
    from papershelf.server.blockops import edit_block
    from papershelf.server.db import connect

    conn = connect(settings)
    try:
        return edit_block(conn, paper_id, block_id, en=en)
    finally:
        conn.close()


def _delete_block(settings, paper_id: int, block_id: str):
    from papershelf.server.blockops import delete_block
    from papershelf.server.db import connect

    conn = connect(settings)
    try:
        return delete_block(conn, paper_id, block_id)
    finally:
        conn.close()


def test_editing_a_block_leaves_another_papers_note_alone(client, settings, tenants):
    """`remap_block_anchors` 删掉映射不了的划痕时，别写到另一篇的笔记上。"""
    _login(client, tenants["a"]["email"], tenants["a"]["pw"])
    hl = _mark(client, tenants["a"]["pid"])
    planted = _plant_note(settings, tenants["a"]["other"], hl["id"])

    res = _edit_en(settings, tenants["a"]["pid"], "b-0002", "Completely rewritten sentence.")
    assert res["ok"], res
    assert any(d["kind"] == "highlight" for d in res["anchors_dropped"]), res  # 划痕确实被删了

    assert _hl_id_of(settings, planted) == hl["id"], \
        "编辑块时写到了另一篇的笔记上"


def test_deleting_a_block_leaves_another_papers_note_alone(client, settings, tenants):
    """`delete_block` 收走划痕时同样只解绑本篇。"""
    _login(client, tenants["a"]["email"], tenants["a"]["pw"])
    hl = _mark(client, tenants["a"]["pid"])
    planted = _plant_note(settings, tenants["a"]["other"], hl["id"])

    res = _delete_block(settings, tenants["a"]["pid"], "b-0002")
    assert res["ok"], res
    assert res["highlights_deleted"] == 1, res

    assert _hl_id_of(settings, planted) == hl["id"], \
        "删块时写到了另一篇的笔记上"
