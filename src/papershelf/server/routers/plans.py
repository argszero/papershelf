"""计划与计划设置 —— 决策①⑦ 的归属载体，⑫ 术语表的挂载点。

⚠️ 一切访问都先过 `require_plan`（用户间完全隔离）。
"""

from __future__ import annotations

import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from ..db import dump_json, rows_to_list, tx, utcnow
from ..repo import plan_glossary, plan_public
from ..security import current_user, get_conn, require_plan

router = APIRouter(prefix="/api/plans", tags=["plans"])


# 计划名的长度规则只写一处，创建与修改共用 —— 否则 `PATCH /api/plans/{id}`
# 会收下 `POST /api/plans` 用 422 拒收的名称（空串、500 字），同一份数据两条路径两个标准。
PlanName = Annotated[str, Field(min_length=1, max_length=200)]

# 目标篇数的界，同样只写一处、创建与修改共用。原先这个界**只在浏览器里**
# （`web/src/pages/Plans.tsx:213` 的输入框 `min={1}`），服务端一个界都没有 ——
# 实测 `POST /api/plans {"goal": -5}` 与 `{"goal": 0}` 都 201 原样落库，而总览
# （`web/src/pages/Overview.tsx:97,225`）直接拿它当除数 ⇒ 「完成 -60%」；
# `{"goal": 2**63}` 更让 sqlite3 抛 `OverflowError`，整条请求变成 500。
# `null` 是「未设目标」（#31），仍然合法。形状与 `papers.py` 的 `year`/`progress` 一致：
# **400 + 一句中文**，不用 pydantic 的 422 —— 前端 `api.ts:34` 只把 `detail` 当字符串用。
GOAL_MIN = 1
GOAL_MAX = 2**63 - 1        # sqlite3 INTEGER 的上限；再大就 OverflowError


def _check_goal(goal: int | None) -> None:
    if goal is None:
        return
    if goal < GOAL_MIN:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "目标篇数须至少 1 篇")
    if goal > GOAL_MAX:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "目标篇数过大")


class PlanIn(BaseModel):
    name: PlanName
    goal: int | None = None
    description: str = ""


class PlanPatch(BaseModel):
    name: PlanName | None = None
    goal: int | None = None
    description: str | None = None


# 术语表条目：`en`/`zh` 是**两个必填位** —— `Translator._glossary_text` 直接拿它们拼
# `- {en} → {zh}`。原先这里收的是 `list[dict[str, Any]]`，只验「是个字典」：实测能存进
# `[{"en": "a"}]` 与 `[{}]`（都回 200），而那个计划的下一次转换会以 `KeyError: 'zh'`
# 失败、`conv_error` 里一个字都不提术语表（#52）。长度规则与 `PlanName` 同款
# （`min_length=1` ⇒ 与兄弟字段一致地接受 `"   "`，这里不改那个口径）。
class GlossaryEntry(BaseModel):
    en: str = Field(min_length=1)
    zh: str = Field(min_length=1)
    note: str | None = None


class GlossaryIn(BaseModel):
    glossary: list[GlossaryEntry] = []       # [{en, zh, note}]（⑫ v1 只做术语表）


@router.get("")
def list_plans(conn: sqlite3.Connection = Depends(get_conn),
               user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    rows = rows_to_list(conn.execute(
        "SELECT * FROM plans WHERE user_id=? ORDER BY created_at DESC", (user["id"],)
    ).fetchall())
    stats = {
        r["plan_id"]: (r["total"], r["done"])
        for r in conn.execute(
            """SELECT plan_id, COUNT(*) AS total,
                      SUM(CASE WHEN status IN ('read','reviewed') THEN 1 ELSE 0 END) AS done
               FROM papers GROUP BY plan_id"""
        ).fetchall()
    }
    return [plan_public(r, *stats.get(r["id"], (0, 0))) for r in rows]


@router.post("", status_code=201)
def create_plan(body: PlanIn, conn: sqlite3.Connection = Depends(get_conn),
                user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _check_goal(body.goal)
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO plans (user_id, name, goal, description, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (user["id"], body.name, body.goal, body.description, utcnow(), utcnow()),
        )
        conn.execute("INSERT INTO plan_settings (plan_id, glossary) VALUES (?,?)",
                     (cur.lastrowid, dump_json([])))
    return plan_public(dict(conn.execute("SELECT * FROM plans WHERE id=?", (cur.lastrowid,)).fetchone()))


@router.get("/{plan_id}")
def get_plan(plan_id: int, conn: sqlite3.Connection = Depends(get_conn),
             user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return plan_public(require_plan(conn, plan_id, user))


@router.patch("/{plan_id}")
def patch_plan(plan_id: int, body: PlanPatch, conn: sqlite3.Connection = Depends(get_conn),
               user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    require_plan(conn, plan_id, user)
    # ⚠️ `body.x is not None` 分不清「没传这个字段」和「显式传 null 来清空」：
    #    编辑抽屉里把「目标篇数」删空会发 `goal: null`，旧逻辑静默忽略 ⇒
    #    界面上报"保存成功"、那个数字却还在（#31）。与 `papers.py::patch_paper` 同一个坑：
    #    `model_fields_set` 才是「这次请求实际带了哪些字段」。
    provided = body.model_fields_set
    sets, args = [], []
    if "name" in provided:
        # `plans.name` 是 NOT NULL（`db.py`）⇒ null 不可能是"清空"，只能是非法值。
        if body.name is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "计划名称不能为空")
        sets.append("name=?")
        args.append(body.name)
    if "goal" in provided:                    # null = 清空目标篇数（列可空）
        _check_goal(body.goal)
        sets.append("goal=?")
        args.append(body.goal)
    if "description" in provided:
        # 说明清空落成空串而不是 NULL：创建路径的缺省值就是 `""`（`PlanIn.description`），
        # 前端 `Plan.description` 也声明成 string 而非可空 —— 两条路径给同一个值。
        sets.append("description=?")
        args.append("" if body.description is None else body.description)
    if sets:
        sets.append("updated_at=?")
        args += [utcnow(), plan_id]
        with tx(conn):
            conn.execute(f"UPDATE plans SET {', '.join(sets)} WHERE id=?", args)
    return plan_public(dict(conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()))


@router.delete("/{plan_id}", status_code=204)
def delete_plan(plan_id: int, conn: sqlite3.Connection = Depends(get_conn),
                user: dict[str, Any] = Depends(current_user),
                settings: Settings = Depends(get_settings)) -> None:
    """删除一个计划，**连同它名下每篇文献的磁盘产物**。

    `DELETE FROM plans` 只级联数据库里的行（`papers`/`docs`/`blocks`/`notes`/`shares`），
    而 PDF、`papers/p<id>/`、`logs/p<id>.log` 是裸文件 —— 级联碰不到它们。原先这条路径
    **一个文件都不收**：删计划 = 库里干净、盘上原名原样留着（实测见
    `tests/test_delete_paper.py::test_deleting_a_plan_reclaims_every_papers_files`）。

    收尾复用 `_remove_paper_files`（与 `DELETE /api/papers/{id}` 同一个函数）——
    一处实现，两条删除路径共用，不新增第二个删除助手。

    ⚠️ **行必须在删之前读出来**：级联删完就查不到 `pdf_path` 了。
    """
    require_plan(conn, plan_id, user)
    papers = rows_to_list(conn.execute(
        "SELECT id, pdf_path FROM papers WHERE plan_id=?", (plan_id,)).fetchall())
    with tx(conn):                      # 级联删 papers/docs/blocks/notes/shares
        conn.execute("DELETE FROM plans WHERE id=?", (plan_id,))
    from .papers import _remove_paper_files

    for paper in papers:
        _remove_paper_files(settings, paper.get("pdf_path"), int(paper["id"]), conn)


@router.get("/{plan_id}/settings")
def get_settings_(plan_id: int, conn: sqlite3.Connection = Depends(get_conn),
                  user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    require_plan(conn, plan_id, user)
    return {"glossary": plan_glossary(conn, plan_id)}


@router.patch("/{plan_id}/settings")
def patch_settings(plan_id: int, body: GlossaryIn, conn: sqlite3.Connection = Depends(get_conn),
                   user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    require_plan(conn, plan_id, user)
    # 落库与回显共用一个形状：`exclude_none=True` ⇒ 没填 `note` 的条目存成 `{en, zh}`
    # （与前端 `GlossaryEntry.note?: string` 一致），不会多出一个 `"note": null`。
    glossary = [e.model_dump(exclude_none=True) for e in body.glossary]
    with tx(conn):
        conn.execute(
            """INSERT INTO plan_settings (plan_id, glossary) VALUES (?,?)
               ON CONFLICT(plan_id) DO UPDATE SET glossary=excluded.glossary""",
            (plan_id, dump_json(glossary)),
        )
    return {"glossary": glossary}
