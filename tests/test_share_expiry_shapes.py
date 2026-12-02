"""`expires_at` 的**形状**不由本项目写 —— 库里可能存着解释不了的值。

为什么单独一个文件：`test_server.py` 的分享用例都从接口造数据，造出来的
`expires_at` 必然是 `expires_in()` 写的带偏移 UTC（那是对的）。而这里要问的是
另一件事：**同一个库被备份、恢复、手工修过之后**，列里躺着一个没有偏移的时间、
或者一段根本不是时间的文本时，三个渲染分享的端点还能不能给出答案。

判据是两层的，缺一不可：
  ① 端点**不抛异常** —— `_seconds_left` 原先只接 `ValueError`，而 naive 值减去
     带偏移的 `utcnow()` 抛的是 `TypeError`，`_share_row` 又是在列表表达式里
     逐行调用它 ⇒ 一行坏数据把整个载荷打成 500；
  ② `state` 与 `seconds_left` 对**同一行**说同一件事 —— 它们原先一个是字符串
     比较、一个是减法，各算一遍就会一个说"活跃、即将到期"另一个说"还剩 0 秒"。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest


@pytest.fixture()
def share(client, make_user):
    """一条正常的分享链接：`(token, plan_id)`。

    只建计划、不建文献 —— 这里测的是分享行的序列化，块数据与它无关。
    """
    email, pw = make_user("shares@tsinghua.edu.cn")
    assert client.post("/api/auth/login",
                      json={"email": email, "password": pw}).status_code == 200
    plan_id = client.post("/api/plans", json={"name": "精读"}).json()["id"]
    token = client.post(f"/api/plans/{plan_id}/shares", json={"hours": 6}).json()["token"]
    return token, plan_id


def _set_expiry(settings, token: str, value) -> None:
    """直接改库 —— 这是本项目写不出来的形状，只能从外面塞进去。"""
    from papershelf.server.db import connect, tx

    conn = connect(settings)
    try:
        with tx(conn):
            conn.execute("UPDATE shares SET expires_at=? WHERE token=?", (value, token))
    finally:
        conn.close()


def test_a_naive_expiry_does_not_break_the_share_list(client, settings, share):
    """没有偏移的时间按 UTC 解释（与 `expires_in()` 同一个时钟），不是按本地时区。

    两小时后的一个 naive 值（**跨过 1 小时**的"即将到期"阈值，否则这条会去测那个
    阈值而不是这条缺陷）：列表要 200、`seconds_left` 落在 7100–7200 之间、
    `state` 是 `active`。改前这里抛 `TypeError`，整个 `GET /api/shares` 500。
    """
    token, plan_id = share
    naive = (datetime.now(timezone.utc) + timedelta(seconds=7199)).replace(
        tzinfo=None).isoformat(timespec="seconds")
    _set_expiry(settings, token, naive)

    for url in ("/api/shares", f"/api/plans/{plan_id}/shares"):
        r = client.get(url)
        assert r.status_code == 200, f"{url} -> {r.status_code} {r.text[:200]}"
        row = r.json()[0]
        assert row["state"] == "active", row
        assert 7100 <= row["seconds_left"] <= 7200, row["seconds_left"]

    anon = client.__class__(client.app_ref)
    payload = anon.get(f"/api/shares/{token}")
    assert payload.status_code == 200, payload.text[:200]
    assert 7100 <= payload.json()["share"]["seconds_left"] <= 7200


def test_a_naive_expiry_in_the_past_is_reported_as_expired(client, settings, share):
    """过去的时间仍走"过期"这条路：所有者列表 200 且 `expired`，访客 410。

    改前所有者的两个列表都是 500 —— 链接明明已经过期了，管理页却打不开。
    """
    token, plan_id = share
    _set_expiry(settings, token, "2000-01-01T00:00:00")

    for url in ("/api/shares", f"/api/plans/{plan_id}/shares"):
        r = client.get(url)
        assert r.status_code == 200, f"{url} -> {r.status_code} {r.text[:200]}"
        row = r.json()[0]
        assert (row["state"], row["seconds_left"]) == ("expired", 0), row

    anon = client.__class__(client.app_ref)
    assert anon.get(f"/api/shares/{token}").status_code == 410


@pytest.mark.parametrize("value", ["not-a-date", 12345, ""])
def test_an_uninterpretable_expiry_is_refused_rather_than_guessed(client, settings, share, value):
    """解释不了的值一律按**已过期**处理 —— 猜"大概没事"就是给一条不该活的链接续命。

    改前这两种形状是**反方向**的：`'not-a-date'` 被字符串比较排到今天之后
    ⇒ `state='expiring'`、`seconds_left=0`、**匿名访客照读 200**；`'12345'`
    则因为 `'1' < '2'` 被当成过期。同一列、同一个判据、两种结论 —— 这不是
    "恰好不对"，是"没有判据"。

    ⚠️ 整数那条是 SQLite 的 TEXT 亲和性把它存成 `'12345'`（不是留在库里当整数），
    所以走的是"解析不出"这条，而不是 `fromisoformat()` 抛 `TypeError` 那条。

    方向与 `_seconds_left` 的注释一致（"无法解析 → 0，失败方向更保守"），也与
    `security.code_cooldown_left` 的 `except (TypeError, ValueError)` 同一条线。
    """
    token, plan_id = share
    _set_expiry(settings, token, value)

    for url in ("/api/shares", f"/api/plans/{plan_id}/shares"):
        r = client.get(url)
        assert r.status_code == 200, f"{url} -> {r.status_code} {r.text[:200]}"
        row = r.json()[0]
        assert (row["state"], row["seconds_left"]) == ("expired", 0), row

    anon = client.__class__(client.app_ref)
    assert anon.get(f"/api/shares/{token}").status_code == 410
    assert anon.get(f"/api/shares/{token}/plans").status_code == 410


def test_one_bad_row_does_not_sink_the_other_links(client, settings, share):
    """`_share_row` 是逐行调用的，坏的那行不该牵连好链接（这就是 500 的杀伤面）。"""
    token, plan_id = share
    good = client.post(f"/api/plans/{plan_id}/shares", json={"hours": 12}).json()["token"]
    _set_expiry(settings, token, "2099-01-01T00:00:00")

    r = client.get("/api/shares")
    assert r.status_code == 200, r.text[:200]
    by_token = {row["token"]: row for row in r.json()}
    assert set(by_token) == {token, good}
    assert by_token[good]["state"] == "active"
    assert by_token[good]["seconds_left"] > 0
