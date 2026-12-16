"""计划目标篇数 `goal` 的界：`null` 可清空，有值须 ≥1 且装得进 sqlite INTEGER。

（2026-12-16，Recon 真实 HTTP + 真实 SQLite 实测后补的回归）

## 病灶：目标篇数的界只在浏览器里

`web/src/pages/Plans.tsx:213` 的输入框有 `min={1}`，而服务端 `POST /api/plans`
与 `PATCH /api/plans/{id}` 原先一个界都没有。实测：

- `{"goal": -5}` / `{"goal": 0}` 都 201/200 原样落库，而总览
  （`web/src/pages/Overview.tsx:97,225`）直接拿它当除数 ⇒ 「已入库 3 篇 · 完成 -60%」；
- `{"goal": 2**63}` 让 sqlite3 抛 `OverflowError`，整条请求变成 **500**。
  这一条**前端发得出去**：输入框没有上界，`type="number"` 里打 20 个数字仍合法。

## 为什么是 400 + 一句中文，而不是 pydantic 的 422

与 `papers.py` 的 `year` / `progress` 同一个理由（`docs/design.md` §5.6b）：
`web/src/api.ts:34` 只把 `detail` 当字符串用，422 的 `detail` 是数组
⇒ 抽屉里的报错横幅会显示 `[object Object]`。

## 拒收 = 库里一个字节都没动
"""

from __future__ import annotations


def _login(client, make_user) -> None:
    email, pw = make_user()
    r = client.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text


def _plans(client) -> dict[int, dict]:
    return {p["id"]: p for p in client.get("/api/plans").json()}


# ── ① 低于 1 的目标篇数：API 收得到，就该被挡（创建与修改同一条规则）─────

def test_a_goal_below_one_is_refused_on_create_and_patch(client, make_user):
    _login(client, make_user)

    for bogus in (-5, 0):
        r = client.post("/api/plans", json={"name": f"g{bogus}", "goal": bogus})
        assert r.status_code == 400, (
            f"POST goal={bogus} 该被 400 拒收，实际 {r.status_code}：{r.text[:200]}")
        assert "目标篇数" in r.json()["detail"], f"报错要说清是哪一列：{r.text[:200]}"
    assert _plans(client) == {}, "被拒的创建却落库了"

    pid = client.post("/api/plans", json={"name": "P", "goal": 7}).json()["id"]
    for bogus in (-5, 0):
        r = client.patch(f"/api/plans/{pid}", json={"goal": bogus})
        assert r.status_code == 400, (
            f"PATCH goal={bogus} 该被 400 拒收，实际 {r.status_code}：{r.text[:200]}")
    assert _plans(client)[pid]["goal"] == 7, "被拒的 PATCH 把目标篇数写进去了"


# ── ② 超过 sqlite INTEGER 上限：修前是 500（OverflowError），修后 400 ────

def test_a_goal_beyond_the_sqlite_integer_is_a_400_not_a_500(client, make_user):
    _login(client, make_user)
    big = 2**63

    r = client.post("/api/plans", json={"name": "巨大", "goal": big})
    assert r.status_code == 400, (
        f"修前这里是 500（sqlite3 OverflowError），实际 {r.status_code}：{r.text[:200]}")
    assert "目标篇数" in r.json()["detail"]

    pid = client.post("/api/plans", json={"name": "P"}).json()["id"]
    r = client.patch(f"/api/plans/{pid}", json={"goal": big})
    assert r.status_code == 400, r.text
    assert _plans(client)[pid]["goal"] is None, "被拒的 PATCH 把目标篇数写进去了"


def test_the_upper_endpoint_still_fits(client, make_user):
    """`2**63 - 1` 是 sqlite 装得下的最大整数 —— 收，且原样读回。"""
    _login(client, make_user)
    top = 2**63 - 1
    r = client.post("/api/plans", json={"name": "顶格", "goal": top})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert client.get(f"/api/plans/{pid}").json()["goal"] == top


# ── ③ 清空仍然合法：null 是「未设目标」，不是 0 ────────────────────────

def test_clearing_the_goal_is_still_allowed(client, make_user):
    _login(client, make_user)
    pid = client.post("/api/plans", json={"name": "P", "goal": 7}).json()["id"]
    r = client.patch(f"/api/plans/{pid}", json={"goal": None})
    assert r.status_code == 200, r.text
    assert client.get(f"/api/plans/{pid}").json()["goal"] is None


# ── ④ 拒收先于写库：同一条请求里的合法字段也不许落地 ─────────────────────

def test_a_refused_goal_takes_the_whole_request_down_with_it(client, make_user):
    """`goal` 越界 + `name` 合法 ⇒ 整条 400，名字也没动。"""
    _login(client, make_user)
    pid = client.post("/api/plans", json={"name": "原名", "goal": 7}).json()["id"]

    r = client.patch(f"/api/plans/{pid}", json={"goal": -5, "name": "顺手改的名"})
    assert r.status_code == 400, r.text

    got = client.get(f"/api/plans/{pid}").json()
    assert (got["name"], got["goal"]) == ("原名", 7), "越界的目标篇数把名字一起带进去了"
