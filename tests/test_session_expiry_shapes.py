"""`sessions.expires_at`：这一列的形状不由本项目写，读法必须是**同一处**。

为什么单独一个文件：`test_server.py` 的会话用例全从接口造数据，造出来的
`expires_at` 必然是 `start_session()` 写的那一种带偏移 UTC（那是对的）。这里问的是
另一件事 —— 同一个库被备份、恢复、手工修过之后，列里躺着**别的偏移**的时刻、
**没有偏移**的时刻、或者一段根本不是时间的文本时，认证面还能不能给出答案。

判据两层：
  ① 读得懂的时刻按**绝对时刻**比：`2026-12-04T13:57:04+08:00` 与
     `2026-12-04T05:57:04+00:00` 是同一瞬间，而改前按**墙钟数字**比 ⇒ 后者看上去
     比前者早 8 小时，一条已经过去的会话被判成有效；
  ② 读不出的过期时间按**过期**（不认这条会话）。改前是**永远有效**：`session_row`
     拿 SQL 的字符串比较判过期，`'not-a-date'` / `'zzz'` 排在所有数字串之后 ⇒
     过期时间已经无法解读的会话可以一直用下去 —— 这是全仓唯一 fail-open 的过期判断。

两条都落在认证面上：`session_user` / `impersonation` / `admin.py` 的会话查询全部
经 `session_row`，所以这里断言 `GET /api/auth/me` 而不只是内部函数。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

EMAIL = "session@tsinghua.edu.cn"
PASSWORD = "session-shape-1"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _seed(settings, *, expires_at: str) -> str:
    """造一条真会话，再把它的 `expires_at` 改成外面那种形状；返回 token。

    下面这些形状都是本项目自己写不出来的（DDL `NOT NULL`、唯一写入端
    `start_session`），只能直接写库。
    """
    from papershelf.server.db import connect
    from papershelf.server.security import create_user, start_session

    conn = connect(settings)
    try:
        conn.execute("DELETE FROM sessions")
        user_id = create_user(conn, email=EMAIL, password=PASSWORD,
                             display_name="形状", status_="active")
        token, _ = start_session(conn, user_id)
        conn.execute("UPDATE sessions SET expires_at=? WHERE token=?", (expires_at, token))
        conn.commit()
        return token
    finally:
        conn.close()


def _conn(settings):
    from papershelf.server.db import connect
    return connect(settings)


def _valid(settings, token: str) -> bool:
    from papershelf.server import security

    conn = _conn(settings)
    try:
        return security.session_row(conn, token) is not None
    finally:
        conn.close()


def test_an_unreadable_expiry_is_refused(settings):
    """读不出的 `expires_at` ⇒ 这条会话不算有效。

    改前它**永不过期**：`'not-a-date'` 与 `'2026-…'` 逐字符比，`'n'` 大于任何数字
    ⇒ SQL 判成「还没到期」⇒ 一行坏数据留下一条永久会话。
    """
    token = _seed(settings, expires_at="not-a-date")
    assert _valid(settings, token) is False, "读不出的过期时间不得放行这条会话"


def test_a_non_date_word_is_refused_too(settings):
    """同一个判据的另一种文本：`'zzz'` 也排在所有数字串之后。"""
    token = _seed(settings, expires_at="zzz")
    assert _valid(settings, token) is False


def test_an_unreadable_expiry_does_not_authenticate_over_http(client, settings):
    """落在认证面上：坏行不得让 `/api/auth/me` 回 200。"""
    from papershelf.server.security import SESSION_COOKIE

    token = _seed(settings, expires_at="not-a-date")
    client.cookies.set(SESSION_COOKIE, token)
    r = client.get("/api/auth/me")
    assert r.status_code == 401, f"读不出的过期时间仍认证通过：{r.status_code} {r.text[:200]}"


def test_a_past_instant_written_in_a_larger_offset_is_refused(settings):
    """`+08:00` 的墙钟数字比同一瞬间的 UTC 大 8 小时 ⇒ 按数字比会放过已过去的会话。

    这条是"按墙钟比"最隐蔽的一面：形状完全合法、看着像未来，实际已经过期一小时。
    """
    past = (_now() - timedelta(hours=1)).astimezone(timezone(timedelta(hours=8)))
    token = _seed(settings, expires_at=past.isoformat(timespec="seconds"))
    assert _valid(settings, token) is False, "同一瞬间已经过去，换个偏移写不该放行"


def test_a_future_instant_written_in_another_offset_is_valid(settings):
    """另一头也要钉住：`+08:00` 写的**未来**时刻仍算有效，别把修法做成"多拒一类"。"""
    future = (_now() + timedelta(hours=1)).astimezone(timezone(timedelta(hours=8)))
    token = _seed(settings, expires_at=future.isoformat(timespec="seconds"))
    assert _valid(settings, token) is True, "还没到期的会话不该被拒"


def test_an_offset_less_future_expiry_is_valid(settings):
    """没有偏移的未来时刻按 **UTC** 解释（与本项目所有写入端同一个时钟）。"""
    naive = (_now() + timedelta(days=1)).replace(tzinfo=None).isoformat(timespec="seconds")
    token = _seed(settings, expires_at=naive)
    assert _valid(settings, token) is True


def test_an_offset_less_past_expiry_is_refused(settings):
    """没有偏移的过去时刻同样按 UTC 读 ⇒ 过期。"""
    naive = (_now() - timedelta(days=1)).replace(tzinfo=None).isoformat(timespec="seconds")
    token = _seed(settings, expires_at=naive)
    assert _valid(settings, token) is False


def test_the_shape_start_session_writes_is_unchanged(client, settings):
    """本方自己写的那一种形状行为一个字不改：正常会话照样认证。

    钉住它是因为这条用例在改前的树上也是绿的 —— 它证明修法没有把正常登录一起拒掉。
    """
    from papershelf.server.security import SESSION_COOKIE

    token = _seed(settings, expires_at=(_now() + timedelta(days=30)).isoformat(timespec="seconds"))
    client.cookies.set(SESSION_COOKIE, token)
    r = client.get("/api/auth/me")
    assert r.status_code == 200, f"正常会话被拒：{r.status_code} {r.text[:200]}"
    assert r.json()["email"] == EMAIL
