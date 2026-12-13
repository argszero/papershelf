"""⑲ 元数据手改：`year` 的范围必须与抽取侧同一条规则（1900–2100）。

（2026-12-13，Recon 实测后补的回归）

## 病灶：同一列两个写入口，只有机器那条带规则

- 机器侧 `pipeline/metadata.py::_as_year` 只收 `1900..2100` 的 int，越界**丢掉**
  —— `docs/design.md:523-524` 写明理由：「`papers.year` 是 INTEGER，喂字符串会静默变 0」、
  「**宁可不写，不能写错** —— 写进去的垃圾会被"不覆盖用户值"的写回逻辑锁死」。
- 手改侧 `PATCH /api/papers/{id}` 原样入库：实测 `0` / `1234` / `9999` / `-5` 全部照存。

代价不是"看着别扭"。`year` 进 `?sort=year`（`year DESC`）和文献库那一列，
而写回逻辑对非空字段**不覆盖**（「用户手填 > 自动抽取」）⇒ 手滑的 `0`
会把这一篇的年份**永久**锁死，之后每次转换抽到的真年份都写不进去。
与 ⑲ 当年「生产 12 篇全叫 original」同一形状（只是换了一列），
也属于 #38 口令长度、#52 术语表条目那一族：**同一份数据两个写入口，规则只落在一侧**。

前端确实能发出这些值：`web/src/pages/PaperMetaDrawer.tsx:55` 是
`year: y ? Number(y) : null`，输入框只挡"非数字"和"超过 4 位"
（`line 101` 的 `slice(0, 4)`），所以 `0000` → `0`、`1234`、`9999` 都发得出去。

## 为什么是 400 + 一句中文，而不是 pydantic 的 422

同一个函数里两个兄弟字段已经是这个形状：`status_` 不在集合内、
`progress` 不在 0–100 都 `raise HTTPException(400, "<一句话>")`。
而且前端 `web/src/api.ts:34` 只把 `detail` 当字符串用，422 的 `detail` 是数组
⇒ 抽屉里的报错横幅会显示 `[object Object]`。

## 拒收 = 库里一个字节都没动

一次 PATCH 同时带越界 `year` 与合法 `title`/`tags` 时整条请求拒收，
不是"年份没写、别的写了"。
"""

from __future__ import annotations

import io


def _import_paper(client, make_user) -> int:
    """上一份 PDF，拿到一篇真行（`conv_state` 停着不动，不需要 LLM）。"""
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


def _row(settings, pid: int) -> dict:
    from papershelf.server.db import connect

    conn = connect(settings)
    try:
        return dict(conn.execute("SELECT * FROM papers WHERE id=?", (pid,)).fetchone())
    finally:
        conn.close()


# ── ① 前端发得出去的那几个越界值：一律拒收，库里不动 ─────────────────────

def test_a_year_the_drawer_can_send_out_of_range_is_refused(client, settings, make_user):
    """`0` / `1234` / `9999` —— 抽屉里都能打出来，越界就该被挡。

    这三条是**主路径**不是边角：输入框只挡非数字和超过 4 位，
    `0000` 打出来就是 `Number("0000") === 0`。
    """
    pid = _import_paper(client, make_user)
    before = _row(settings, pid)

    for bogus in (0, 1234, 9999):
        r = client.patch(f"/api/papers/{pid}", json={"year": bogus})
        assert r.status_code == 400, (
            f"year={bogus} 该被 400 拒收，实际 {r.status_code}：{r.text[:200]}")
        assert "年份" in r.json()["detail"], f"报错要说清是哪一列：{r.text[:200]}"
        assert _row(settings, pid)["year"] == before["year"], f"被拒了却把 {bogus} 写进去了"


def test_a_negative_year_is_refused(client, settings, make_user):
    """负年份前端打不出来，但 API 收得到 —— 前端形状不是服务端的挡箭牌。"""
    pid = _import_paper(client, make_user)
    r = client.patch(f"/api/papers/{pid}", json={"year": -5})
    assert r.status_code == 400, r.text
    assert _row(settings, pid)["year"] is None


# ── ② 边界：1900 / 2100 收，1899 / 2101 不收（与 `_as_year` 同一对端点）──

def test_the_range_endpoints_follow_the_extractor(client, settings, make_user):
    pid = _import_paper(client, make_user)

    for ok in (1900, 2100):
        r = client.patch(f"/api/papers/{pid}", json={"year": ok})
        assert r.status_code == 200, f"year={ok} 是合法的，却被拒：{r.text[:200]}"
        assert _row(settings, pid)["year"] == ok

    for bad in (1899, 2101):
        r = client.patch(f"/api/papers/{pid}", json={"year": bad})
        assert r.status_code == 400, f"year={bad} 该被拒，实际 {r.status_code}"
        assert _row(settings, pid)["year"] == 2100, "被拒的写入不许留痕"


# ── ③ 清空仍然合法：null 是"没有年份"，不是"公元 0 年" ───────────────────

def test_clearing_the_year_is_still_allowed(client, settings, make_user):
    """抽屉把空输入框发成 `null`（`PaperMetaDrawer.tsx:43-45` 的注释就是这件事）。"""
    pid = _import_paper(client, make_user)
    assert client.patch(f"/api/papers/{pid}", json={"year": 2024}).status_code == 200

    r = client.patch(f"/api/papers/{pid}", json={"year": None})
    assert r.status_code == 200, r.text
    assert _row(settings, pid)["year"] is None


# ── ④ 拒收先于写库：同一条请求里的合法字段也不许落地 ─────────────────────

def test_a_refused_year_takes_the_whole_request_down_with_it(client, settings, make_user):
    """`year` 越界 + `title`/`tags` 合法 ⇒ 整条 400，标题与标签都没动。

    「拒收」只能有一种含义：库里一个字节都没动。否则用户看到报错、
    界面却已经悄悄改了一半，比接受垃圾值更难查。
    """
    pid = _import_paper(client, make_user)
    before = _row(settings, pid)

    r = client.patch(f"/api/papers/{pid}",
                     json={"year": 9999, "title": "顺手改的标题", "tags": ["综述"]})
    assert r.status_code == 400, r.text

    after = _row(settings, pid)
    assert after["title"] == before["title"], "越界的年份把标题一起带进去了"
    assert after["tags"] == before["tags"]
    assert after["updated_at"] == before["updated_at"], "被拒的请求不该刷新 updated_at"
    assert after["year"] == before["year"]
