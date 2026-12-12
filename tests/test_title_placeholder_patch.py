"""⑲ 占位标题标记：撤标记的判据是「标题**真的变了**」，不是「这次请求里标题非空」。

（2026-12-13，Recon 实测后补的回归）

## 病灶两半

1. **没改标题也会被撤标记**：`PATCH /api/papers/{id}` 原先一句
   `if (body.title or "").strip(): sets.append("title_is_placeholder=0")` ——
   判的是"这次请求里的标题非空"。而元数据抽屉**每次保存都发整个对象**
   （`web/src/pages/PaperMetaDrawer.tsx`：`title: title.trim()`），于是
   「打开抽屉只改年份再保存」会把占位值原样送回来 ⇒ 标记被撤 ⇒ 之后任何一次转换
   抽到的真标题都写不进去（`_writeback_meta` 见标记为 0 就返回），
   与 ⑲ 当年「生产 12 篇全叫 original」是同一个现象。触发面是"转换还没成 / 没成时先改元数据"。
2. **清空标题时一个字都不写**：代码注释写着「清空标题则视同仍是占位（没什么可保护的）」，
   实现里那一支却什么都不做 ⇒ 标记停在 0 ⇒ 这一篇**永远**补不上标题。

修法只动一处判定：收到**与库里相同的标题**不碰标记；收到**空**置 1；收到**不同的非空**置 0。

## 为什么要走真 HTTP + 真 `_writeback_meta`

只断言 `patch_paper` 写了哪个字段，测不到用户看得见的那一半（"真标题能不能落地"）——
所以每条用例都跑到写回为止，断言库里最终的 `title`。
"""

from __future__ import annotations

import io


def _import_placeholder_paper(client, make_user) -> int:
    """上传一篇 PDF，拿到**占位形态**的行：`title='original'`、`title_is_placeholder=1`。"""
    email, pw = make_user()
    login = client.post("/api/auth/login", json={"email": email, "password": pw})
    assert login.status_code == 200, login.text
    plan_id = client.post("/api/plans", json={"name": "精读"}).json()["id"]
    up = client.post(f"/api/plans/{plan_id}/papers/upload",
                     files={"files": ("original.pdf", io.BytesIO(b"%PDF-1.4\n%fake"),
                                      "application/pdf")},
                     data={"background_convert": "false"})
    assert up.status_code == 201, up.text
    return int(up.json()[0]["id"])


def _flag(settings, pid: int) -> int:
    from papershelf.server.db import connect

    conn = connect(settings)
    try:
        return int(conn.execute("SELECT title_is_placeholder FROM papers WHERE id=?",
                                (pid,)).fetchone()["title_is_placeholder"])
    finally:
        conn.close()


def _extract_into(settings, pid: int, meta: dict) -> str:
    """跑一次真的 `_writeback_meta`（转换完成时的写回），返回落库后的 `title`。"""
    from papershelf.server.converter import _writeback_meta
    from papershelf.server.db import connect

    conn = connect(settings)
    try:
        row = dict(conn.execute("SELECT * FROM papers WHERE id=?", (pid,)).fetchone())
        _writeback_meta(conn, pid, row, meta, tokens=1)
        return conn.execute("SELECT title FROM papers WHERE id=?", (pid,)).fetchone()["title"]
    finally:
        conn.close()


# ── ① 标题原样送回来（抽屉的主路径）不得撤标记 ────────────────────────────

def test_a_save_that_keeps_the_title_extractable(client, settings, make_user):
    """只改年份、标题原样送回 ⇒ 标记仍是 1，抽到的真标题照常落地。

    这条是**主路径**而不是边角：抽屉每次保存都发整个对象，任何一次"顺手改个标签/年份"
    都会走到这里。
    """
    pid = _import_placeholder_paper(client, make_user)
    assert _flag(settings, pid) == 1

    r = client.patch(f"/api/papers/{pid}", json={"title": "original", "year": 2024})
    assert r.status_code == 200, r.text
    assert r.json()["year"] == 2024
    assert _flag(settings, pid) == 1, "标题一个字没改，占位标记却被撤掉了"

    assert _extract_into(settings, pid, {"title_en": "Toward closed-loop"}) \
        == "Toward closed-loop", "标记被撤的代价：抽到的真标题写不进去了"


# ── ② 清空标题 = 交还给抽取（与代码注释的口径一致）──────────────────────

def test_clearing_the_title_hands_the_paper_back_to_extraction(client, settings, make_user):
    """用户把自己起过的标题清空 ⇒ 标记回到 1，下次转换能把标题填回来。

    原先这一支什么都不写：标记停在 0，`_writeback_meta` 见 0 就返回 ⇒ 永久空标题。
    """
    pid = _import_placeholder_paper(client, make_user)
    client.patch(f"/api/papers/{pid}", json={"title": "我自己起的名字"})
    assert _flag(settings, pid) == 0

    r = client.patch(f"/api/papers/{pid}", json={"title": ""})
    assert r.status_code == 200, r.text
    assert _flag(settings, pid) == 1, "清空标题后仍占着「不许覆盖」，这一篇就永远补不上"

    assert _extract_into(settings, pid, {"title_zh": "机器抽到的标题"}) == "机器抽到的标题"


# ── ③ 真的改了名：护栏照旧，一个字都不许覆盖 ─────────────────────────────

def test_a_renamed_title_stays_protected_from_extraction(client, settings, make_user):
    pid = _import_placeholder_paper(client, make_user)
    r = client.patch(f"/api/papers/{pid}", json={"title": "我起的名字"})
    assert r.status_code == 200 and r.json()["title"] == "我起的名字"
    assert _flag(settings, pid) == 0

    assert _extract_into(settings, pid, {"title_en": "Machine title",
                                         "title_zh": "机器标题"}) == "我起的名字"


# ── ④ 压根没带标题的保存（改标签/进度）不碰标记 ─────────────────────────

def test_a_save_without_a_title_leaves_the_flag_alone(client, settings, make_user):
    pid = _import_placeholder_paper(client, make_user)
    client.patch(f"/api/papers/{pid}", json={"tags": ["综述"]})
    assert _flag(settings, pid) == 1, "没带 title 的请求不该碰这一列"
