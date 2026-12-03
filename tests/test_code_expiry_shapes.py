"""`verification_codes` 的两个时间：形状不由本项目写，读法必须是**同一处**。

为什么单独一个文件：`test_server.py` 的验证码用例全从接口造数据，造出来的
`created_at` / `expires_at` 必然是 `issue_code()` 写的带偏移 UTC（那是对的）。
这里问的是另一件事 —— 同一个库被备份、恢复、手工修过之后，列里躺着
**没有偏移的时间**、或者一段根本不是时间的文本时，发码口与校验口还能不能给出答案。

判据同样是两层：
  ① `code_cooldown_left` 与 `consume_code` **不抛异常**：`fromisoformat('…T02:14:00')`
     解得出 naive datetime ⇒ `except (TypeError, ValueError)` 接不住，下一行拿它去减
     带偏移的 `now` 抛 `TypeError`，于是一行坏数据把 `POST /api/auth/register/code`
     打成 500（挡在冷却之前，所以下面这条用例断言 429 而不是 200）；
  ② 过期与否只有一个判据：`consume_code` 原先拿**字符串**比 `expires_at <= utcnow()`，
     对别的形状就答成另一个问题 —— `'not-a-date'` 排在所有数字串之后 ⇒ 这个码
     **永不过期**；带空格的时刻排在同样内容带 `T` 的时刻之前 ⇒ 还有效的码被判过期。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

EMAIL = "codes@tsinghua.edu.cn"
PURPOSE = "register"
CODE = "123456"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _seed(settings, *, created_at: str, expires_at: str) -> None:
    """直接写库 —— 下面这些形状都是本项目自己写不出来的，只能从外面塞。"""
    from papershelf.server.db import connect
    from papershelf.server.security import _hash_code

    conn = connect(settings)
    try:
        conn.execute("DELETE FROM verification_codes")
        conn.execute(
            "INSERT INTO verification_codes"
            " (email, purpose, code_hash, attempts, created_at, expires_at)"
            " VALUES (?,?,?,0,?,?)",
            (EMAIL, PURPOSE, _hash_code(EMAIL, PURPOSE, CODE), created_at, expires_at),
        )
        conn.commit()
    finally:
        conn.close()


def _conn(settings):
    from papershelf.server.db import connect
    return connect(settings)


def _enable_smtp(monkeypatch) -> None:
    """只配出「自助注册是开的」这一个条件；下面的用例都停在发信之前，不会真的发信。"""
    monkeypatch.setenv("PAPERSHELF_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("PAPERSHELF_SMTP_FROM", "noreply@example.com")
    from papershelf.server.config import get_settings

    get_settings(refresh=True)


def test_an_offset_less_created_at_does_not_500_the_send_code_endpoint(
        client, settings, monkeypatch):
    """没有偏移的 `created_at` 按 UTC 解释 ⇒ 5 秒前发的码，冷却还剩约 55 秒（429）。

    改前：`TypeError` 冒出 `code_cooldown_left`（`routers/auth.py` 不接）⇒ 500。
    断言 429 而不是 200 是有意的：冷却判断**挡在发信之前**，所以这条用例
    不需要 SMTP 真的能发出去，也就不会碰到网络。
    """
    _enable_smtp(monkeypatch)
    naive = (_now() - timedelta(seconds=5)).replace(tzinfo=None).isoformat(timespec="seconds")
    _seed(settings, created_at=naive, expires_at="")

    r = client.post("/api/auth/register/code", json={"email": EMAIL})
    assert r.status_code == 429, f"应当回「请 N 秒后再试」，实际 {r.status_code}: {r.text[:200]}"
    assert "秒后再试" in r.text


def test_an_offset_less_created_at_still_counts_the_cooldown(settings):
    """同一个判据的直接读数：naive ⇒ 与带偏移同一个时钟，剩 45–60 秒。"""
    from papershelf.server import security

    naive = (_now() - timedelta(seconds=5)).replace(tzinfo=None).isoformat(timespec="seconds")
    _seed(settings, created_at=naive, expires_at="")
    conn = _conn(settings)
    try:
        left = security.code_cooldown_left(conn, email=EMAIL, purpose=PURPOSE, settings=settings)
    finally:
        conn.close()
    assert 45 <= left <= 60, f"5 秒前发的码应还剩约 55 秒冷却，实际 {left}"


def test_an_unreadable_created_at_leaves_no_cooldown(settings):
    """读不出的 `created_at` ⇒ 0（可以发）。这一支是**原有**行为，钉住别被顺手改成 429。

    猜"大概刚发过"会让一个永远修不好的行把该邮箱的发码权限永久锁死。
    """
    from papershelf.server import security

    _seed(settings, created_at="not-a-date", expires_at="")
    conn = _conn(settings)
    try:
        assert security.code_cooldown_left(
            conn, email=EMAIL, purpose=PURPOSE, settings=settings) == 0
    finally:
        conn.close()


def test_an_unreadable_expiry_is_refused(settings):
    """读不出的 `expires_at` ⇒ 当作已过期（拒绝并删行）。

    改前它是**永远有效**：`'not-a-date' <= '2026-…'` 逐字符比，`'n'` 大于任何数字
    ⇒ 判成「没过期」⇒ 这个码越过 10 分钟 TTL 一直能换账号。
    """
    from papershelf.server import security

    _seed(settings, created_at=_now().isoformat(timespec="seconds"), expires_at="not-a-date")
    conn = _conn(settings)
    try:
        assert security.consume_code(conn, email=EMAIL, purpose=PURPOSE, code=CODE,
                                     settings=settings) is False, "读不出的过期时间不得放行"
    finally:
        conn.close()


def test_an_offset_less_expiry_written_with_a_space_is_still_valid(settings):
    """10 分钟后的 naive 时刻（空格分隔）⇒ 仍然有效。

    改前被**字符串顺序**判成过期：`'… 02:14:00'` 里的空格小于 `'…T02:0…'` 的 `T`
    ⇒ 整串排在「现在」之前 ⇒ 一个还没到期的码被拒。
    """
    from papershelf.server import security

    space_sep = (_now() + timedelta(minutes=10)).replace(
        tzinfo=None).isoformat(sep=" ", timespec="seconds")
    _seed(settings, created_at=_now().isoformat(timespec="seconds"), expires_at=space_sep)
    conn = _conn(settings)
    try:
        assert security.consume_code(conn, email=EMAIL, purpose=PURPOSE, code=CODE,
                                     settings=settings) is True, "还没到期的码不该被拒"
    finally:
        conn.close()
