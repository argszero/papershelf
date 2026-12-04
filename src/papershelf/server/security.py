"""认证与授权 —— 决策①⑦⑭⑮㉑ 的落地。

- 密码：argon2id
- 会话：**服务端 sessions 表 + 签名 cookie**（待定项 1 的提案）——
  存表是为了能撤销、能列出登录设备；签名是为了防篡改。
- 注册：⑭ 限 `.edu.cn` 白名单；⑮ SMTP 未配则**自动关闭**自助注册（改由管理员开号）。
- 隔离：一切资源访问都要过 `require_plan_owner` / `require_paper_owner`（决策① 用户间完全隔离）。
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status
from pydantic import Field

from .config import Settings, get_settings
from .db import dump_json, expires_in, new_token, rows_to_list, utcnow, tx

SESSION_COOKIE = "papershelf_session"
SESSION_DAYS = 30

_ph = PasswordHasher()
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-zA-Z]{2,}$")


# ── 密码 ──────────────────────────────────────────────────────────────────
# 口令的长度规则只写一处，四个入口共用：开号（`CreateUserIn`）、管理员改口令
# （`PatchUserIn`）、注册（`RegisterIn`）、找回（`ResetIn`）—— 与 `plans.PlanName`
# 同一取向。原先只有管理员改口令那条没有约束，于是 `PATCH /api/admin/users/{id}`
# 收下了 `POST /api/admin/users` 用 422 拒收的口令：一位、空串、五千位全收（#38）。
# 空串不再是「静默不改口令」的写法：这个体是 patch，字段缺省才表示不改。
PASSWORD_MIN_LEN = 8
PASSWORD_MAX_LEN = 200
# `ensure_admin` 在启动引导时读的也是这两个数（它不是请求体，拿不到类型约束）。
AccountPassword = Annotated[
    str, Field(min_length=PASSWORD_MIN_LEN, max_length=PASSWORD_MAX_LEN)
]


def hash_password(raw: str) -> str:
    return _ph.hash(raw)


def verify_password(stored: str, raw: str) -> bool:
    try:
        return _ph.verify(stored, raw)
    except (VerifyMismatchError, Exception):
        return False


# ── 邮箱白名单（⑭）────────────────────────────────────────────────────────
def email_allowed(email: str, settings: Settings) -> bool:
    if not _EMAIL_RE.match(email or ""):
        return False
    domains = settings.allowed_domains
    if not domains:
        return True
    domain = email.rsplit("@", 1)[-1].lower()
    return any(domain == d or domain.endswith("." + d) for d in domains)


# ── 注册 / 激活 ───────────────────────────────────────────────────────────
def create_user(
    conn: sqlite3.Connection,
    *,
    email: str,
    password: str,
    display_name: str = "",
    status_: str = "pending",
    is_admin: bool = False,
    consent_version: str | None = None,
) -> int:
    """建号。`consent_version` 非空时**同时记录同意时刻**（用户协议的举证凭据）。"""
    with tx(conn):
        cur = conn.execute(
            """INSERT INTO users
                 (email, password_hash, display_name, status, is_admin, created_at,
                  consent_version, consent_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (email.lower().strip(), hash_password(password), display_name,
             status_, 1 if is_admin else 0, utcnow(),
             consent_version, utcnow() if consent_version else None),
        )
        return int(cur.lastrowid)


def user_by_email(conn: sqlite3.Connection, email: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM users WHERE email = ?", (email.lower().strip(),)).fetchone()
    return dict(row) if row else None


def activate_user(conn: sqlite3.Connection, user_id: int) -> None:
    with tx(conn):
        conn.execute("UPDATE users SET status='active', activated_at=? WHERE id=?",
                     (utcnow(), user_id))


# ── 邮箱验证码（⑭：注册与忘记密码共用）────────────────────────────────────
# 只存哈希：验证码 6 位数字、空间只有 10^6，但库里落哈希能挡住"读到库直接登录"。
# 单次有效（用完即删）+ 失败次数上限（超限作废）→ 暴力尝试在 TTL 内不可能成功。
CODE_PURPOSES = ("register", "reset")


def _hash_code(email: str, purpose: str, code: str) -> str:
    """带 email/purpose 盐，避免同一验证码在不同邮箱/用途间通用。"""
    return hashlib.sha256(f"{email.lower().strip()}|{purpose}|{code}".encode()).hexdigest()


def issue_code(conn: sqlite3.Connection, *, email: str, purpose: str, settings: Settings) -> str:
    """生成并存下一个验证码，返回**明文**（只此一次，供发信）。

    ⚠️ 冷却时间在调用方之前判（要能返回"还要等 N 秒"），这里只负责写库。
    """
    email = email.lower().strip()
    code = f"{secrets.randbelow(1_000_000):06d}"
    now = datetime.now(timezone.utc)
    exp = (now + timedelta(seconds=max(60, settings.code_ttl_seconds))).isoformat(timespec="seconds")
    with tx(conn):
        conn.execute(
            """INSERT INTO verification_codes (email, purpose, code_hash, attempts, created_at, expires_at)
               VALUES (?,?,?,0,?,?)
               ON CONFLICT(email, purpose) DO UPDATE SET
                 code_hash=excluded.code_hash, attempts=0,
                 created_at=excluded.created_at, expires_at=excluded.expires_at""",
            (email, purpose, _hash_code(email, purpose, code),
             now.isoformat(timespec="seconds"), exp),
        )
    return code


def _stored_time(value: Any) -> datetime | None:
    """把这一列里存的时间读成一个**带时区的时刻**；读不出来 → `None`。

    为什么不直接 `datetime.fromisoformat()` 就完事：这一列的**形状**不由本项目决定。
    唯一写入端（`issue_code`）写的是带 `+00:00` 的 UTC，但库会被备份、恢复、手工修
    （`docs/install.md` 把那个 SQLite 文件本身当备份单位），于是别的形状照样躺得进来。

    没有偏移的按 **UTC** 解释 —— 与本项目所有写入端同一个时钟，而不是按服务器本地
    时区。`fromisoformat()` 对非字符串抛 `TypeError`；更隐蔽的是它对
    `'…T02:14:00'`（无偏移）**解得出一个 naive datetime**，所以只接住异常并不够 ——
    拿那个值去减带偏移的 `now` 仍是 `TypeError`，而它在调用方是**冷却判断之前**，
    于是一行坏数据把 `POST /api/auth/register/code` 打成 500（#46）。

    姊妹实现：`routers/shares.py::_expiry_at`（#44 为 `shares.expires_at` 立的同一条线）。
    """
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def code_cooldown_left(conn: sqlite3.Connection, *, email: str, purpose: str,
                       settings: Settings) -> int:
    """同邮箱同用途的剩余冷却秒数（0 = 可以发）。

    读不出的 `created_at` → 0：猜"大概刚发过"会让一个永远修不好的行把该邮箱的
    发码权限**永久锁死**，而"可以发"最坏只是多发一封邮件。
    """
    row = conn.execute(
        "SELECT created_at FROM verification_codes WHERE email=? AND purpose=?",
        (email.lower().strip(), purpose),
    ).fetchone()
    if row is None:
        return 0
    sent = _stored_time(row["created_at"])
    if sent is None:
        return 0
    elapsed = (datetime.now(timezone.utc) - sent).total_seconds()
    return max(0, int(settings.code_cooldown_seconds - elapsed))


def consume_code(conn: sqlite3.Connection, *, email: str, purpose: str, code: str,
                 settings: Settings) -> bool:
    """校验并**作废**验证码（单次有效）。失败累加次数，超限直接删掉要求重取。

    返回 False 时调用方只需回一句"验证码不正确或已过期" ——
    不区分"没发过/过期/码错"，避免给出可用于枚举的差异信息。
    """
    email = email.lower().strip()
    row = conn.execute(
        "SELECT * FROM verification_codes WHERE email=? AND purpose=?", (email, purpose)
    ).fetchone()
    if row is None:
        return False
    # 过期与否与冷却同读 `_stored_time`。原先这一行是**字符串**比较
    # （`<= utcnow()`）：对同样的形状恰好排得对，对别的形状答的是另一个问题 ——
    # `'not-a-date'` 排在所有数字串之后 ⇒ 这个码**永不过期**，越过 10 分钟 TTL
    # 一直能换账号；带空格的时刻排在同样内容带 `T` 的时刻之前 ⇒ 还有效的码被拒。
    # 读不出就按过期（失败方向是保守的：一个年代不明的码不该被认）。
    exp = _stored_time(row["expires_at"])
    expired = exp is None or exp <= datetime.now(timezone.utc)
    ok = (not expired) and secrets.compare_digest(
        str(row["code_hash"]), _hash_code(email, purpose, (code or "").strip())
    )
    if not ok:
        attempts = int(row["attempts"]) + 1
        with tx(conn):
            if expired or attempts >= max(1, settings.code_max_attempts):
                conn.execute("DELETE FROM verification_codes WHERE email=? AND purpose=?",
                             (email, purpose))
            else:
                conn.execute(
                    "UPDATE verification_codes SET attempts=? WHERE email=? AND purpose=?",
                    (attempts, email, purpose),
                )
        return False
    with tx(conn):
        conn.execute("DELETE FROM verification_codes WHERE email=? AND purpose=?", (email, purpose))
    return True


def apply_password(conn: sqlite3.Connection, user_id: int, new_password: str) -> None:
    """`set_password` 的**不带事务**内核：写口令 + 踢掉该用户所有会话。

    拆出来与 `repo.write_doc` 同一理由（`db.tx` 不可重入）：管理员那条
    `PATCH /api/admin/users/{id}` 要把口令连同状态/管理员标记写在**同一次提交**里 ——
    改密与踢会话若分成两次提交，中途崩一下就会留下"新口令已生效、旧 cookie 还能用"，
    而那正是这条规矩要堵的窗口（#35）。
    """
    conn.execute("UPDATE users SET password_hash=? WHERE id=?",
                 (hash_password(new_password), user_id))
    conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def set_password(conn: sqlite3.Connection, user_id: int, new_password: str) -> None:
    """重置口令，并**踢掉该用户所有会话**（改密后旧 cookie 必须立即失效）。"""
    with tx(conn):
        apply_password(conn, user_id, new_password)


def ensure_admin(conn: sqlite3.Connection, email: str, password: str) -> int:
    """首次启动引导：`PAPERSHELF_ADMIN_EMAIL` 指定的账号成为管理员（§7）。

    ⚠️ 安全约束（**不要改回默认密码**）：绝不允许"没设密码就随机生成"这种静默开号——
    自托管实例一旦暴露端口，配错的 ADMIN_EMAIL 配上猜不到的密码等于把人锁在门外，
    而随机密码又只写进日志/无处可见。所以**必须显式给出密码**，否则直接报错，
    引导失败可见、可修，不给任何后门。

    口令**轮换**也算一次改密：`PAPERSHELF_ADMIN_PASSWORD` 换了再启动，该账号的既有会话
    全部作废（与自助重置、管理员重置同一条规矩）；口令没变的重启则会话照旧（#39）。
    """
    if not password or len(password) < PASSWORD_MIN_LEN:
        raise ValueError(
            "PAPERSHELF_ADMIN_PASSWORD 未设置或过短（≥8 位）；"
            "首次引导需要它来创建/校验管理员账号"
        )
    existing = user_by_email(conn, email)
    if existing:
        # 口令**没变**就既不重写哈希、也不踢会话：`ensure_admin` 每次启动都跑，而
        # "部署一次/重启一次"不是"改了口令"—— 一律删会话等于每次重启把所有人（含管理员
        # 自己）踢下线，而重启恰恰是这台机器上最常发生的事。
        # 反过来，口令**换了**必须踢：环境变量正是"口令本身泄漏了"时操作者会改的那一处，
        # 留着旧 cookie 就是"以为封了号、实际还能用 `SESSION_DAYS` 天"（#39）。
        #
        # 判据只能是"存着的哈希认不认这个口令"：`hash_password` 每次生成新盐，同一口令
        # 两次写进去的字符串并不相同 ⇒ 拿新旧哈希相比分不出"没变"与"换了"。
        rotated = not verify_password(existing["password_hash"] or "", password)
        with tx(conn):
            conn.execute("UPDATE users SET is_admin=1, status='active' WHERE id=?",
                         (existing["id"],))
            if rotated:
                # 写哈希 + `DELETE FROM sessions` 落在**同一次** `tx` 里：`db.tx` 不可重入，
                # 所以用不带事务的内核（与管理员改口令的 `patch_user` 同一写法）。
                apply_password(conn, int(existing["id"]), password)
        return int(existing["id"])
    return create_user(conn, email=email, password=password,
                       display_name="管理员", status_="active", is_admin=True)


# ── 会话 ──────────────────────────────────────────────────────────────────
def start_session(conn: sqlite3.Connection, user_id: int) -> tuple[str, str]:
    token = new_token(32)
    exp = expires_in(SESSION_DAYS)
    with tx(conn):
        conn.execute("INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                     (token, user_id, utcnow(), exp))
    return token, exp or ""


def end_session(conn: sqlite3.Connection, token: str) -> None:
    with tx(conn):
        conn.execute("DELETE FROM sessions WHERE token=?", (token,))


def _session_live(expires_at: Any) -> bool:
    """这条会话还在有效期内吗？**读不出的过期时间 → 不算有效**。

    与 `consume_code` 的过期判断同一条线（`_stored_time` 一处解析、无偏移按 UTC），
    方向也一致：读不出就按过期。会话是认证凭据，一个年代不明的 `expires_at` 不该
    继续放行 —— 这一支原先恰好相反，是全仓唯一 fail-open 的过期判断（#48）。

    `expires_at IS NULL` 按"不过期"处理，保持原先那支 SQL 的语义。DDL 里它是
    `NOT NULL`，真正的写入端 `start_session` 也总会写一个值，所以这条分支不可达；
    留着只是别让一次修法顺手改动一处与本缺陷无关的行为。
    """
    if expires_at is None:
        return True
    stored = _stored_time(expires_at)
    if stored is None:
        return False
    return stored > datetime.now(timezone.utc)


def session_row(conn: sqlite3.Connection, token: str | None) -> dict[str, Any] | None:
    """会话行本身（含冒充目标）。过期、或**登录者**已不是 active 的一律当作没有。

    判 `status` 用的是 `s.user_id`（真正登录的人）而不是冒充目标：管理员被停用时
    整条会话必须立刻失效，不能因为"目标是 active"就继续用下去。

    过期与否**不能**交给 SQL 的字符串比较：`s.expires_at > utcnow()` 只在本项目自己
    写的那一种形状（`isoformat(timespec="seconds")`，带 `+00:00`）下逐字符序恰好等于
    时间序。换成别的偏移就成了另一个问题 —— `+08:00` 的墙钟数字比同一瞬间的 UTC 大
    八小时，一条**已经过去**的会话照样判有效；换成不是时间的文本更糟 —— `'n'`/`'z'`
    排在所有数字之后 ⇒ 那条会话**永不过期**（#48）。这一列的形状不由本项目决定
    （`docs/install.md` §5 把 SQLite 文件本身当备份单位），所以改取出行、按绝对时刻比。
    """
    if not token:
        return None
    row = conn.execute(
        """SELECT s.token, s.user_id, s.expires_at, s.act_as_user_id, s.act_as_at, u.status
           FROM sessions s JOIN users u ON u.id = s.user_id
           WHERE s.token=?""",
        (token,),
    ).fetchone()
    if row is None or row["status"] != "active":
        return None
    if not _session_live(row["expires_at"]):
        return None
    return dict(row)


def impersonation(conn: sqlite3.Connection, token: str | None) -> dict[str, Any] | None:
    """当前会话的冒充信息（前端横幅用）；不在冒充时返回 None。"""
    sess = session_row(conn, token)
    if sess is None or not sess["act_as_user_id"]:
        return None
    # 目标被删除/停用时 `session_user` 已经退回登录者本人，横幅必须跟着消失 ——
    # 否则界面会一边显示管理员自己的数据、一边说"正在以某人身份查看"。
    # 把这条判断放在这里而不是 `session_user` 里：读路径不落写。
    target = conn.execute("SELECT status FROM users WHERE id=?",
                          (sess["act_as_user_id"],)).fetchone()
    if target is None or target["status"] != "active":
        return None
    actor = conn.execute("SELECT id, email FROM users WHERE id=?", (sess["user_id"],)).fetchone()
    if actor is None:
        return None
    return {"actor_id": actor["id"], "actor_email": actor["email"],
            "since": sess["act_as_at"] or ""}


def session_user(conn: sqlite3.Connection, token: str | None) -> dict[str, Any] | None:
    """这条会话**此刻代表谁** —— 管理员冒充时就是目标用户。

    这是「以他人身份查看」唯一生效的地方：`require_paper` / `require_plan` 一个字没改，
    它们照旧拿这个 id 去比 `pl.user_id`，所以冒充期间管理员看到的就是目标的真实数据，
    而普通用户之间仍然完全隔离（决策①）。放宽归属校验等于对所有人开门，那条路不走。
    """
    sess = session_row(conn, token)
    if sess is None:
        return None
    row = conn.execute("SELECT * FROM users WHERE id=?",
                       (sess["act_as_user_id"] or sess["user_id"],)).fetchone()
    if (row is None or row["status"] != "active") and sess["act_as_user_id"]:
        # 冒充目标已被删除或停用 ⇒ 这条旁路自动失效，退回登录者本人。
        # **不写库**：读路径不落写，前端下次 `me()` 就会发现横幅自己消失了。
        row = conn.execute("SELECT * FROM users WHERE id=?", (sess["user_id"],)).fetchone()
    if row is None or row["status"] != "active":
        return None
    return dict(row)


# ── FastAPI 依赖 ──────────────────────────────────────────────────────────
def get_conn(request: Request):
    """每请求一个连接（SQLite 单文件，够用；WAL 下并发读不互相阻塞）。"""
    conn = request.app.state.conn_factory()
    try:
        yield conn
    finally:
        conn.close()


def current_user(request: Request, conn=Depends(get_conn)) -> dict[str, Any]:
    user = session_user(conn, request.cookies.get(SESSION_COOKIE))
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "未登录")
    return user


def current_admin(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if not user.get("is_admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "需要管理员权限")
    return user


# ── 归属校验（决策① 用户间完全隔离）──────────────────────────────────────
def require_plan(conn: sqlite3.Connection, plan_id: int, user: dict[str, Any]) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if row is None or row["user_id"] != user["id"]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "计划不存在")
    return dict(row)


def require_paper(conn: sqlite3.Connection, paper_id: int, user: dict[str, Any]) -> dict[str, Any]:
    row = conn.execute(
        """SELECT p.* FROM papers p JOIN plans pl ON pl.id = p.plan_id
           WHERE p.id=? AND pl.user_id=?""",
        (paper_id, user["id"]),
    ).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文献不存在")
    return dict(row)


__all__ = [
    "SESSION_COOKIE", "SESSION_DAYS", "CODE_PURPOSES", "AccountPassword", "activate_user",
    "apply_password",
    "code_cooldown_left",
    "consume_code", "create_user", "current_admin",
    "current_user", "email_allowed", "end_session", "ensure_admin", "get_conn",
    "hash_password", "impersonation", "issue_code", "require_paper", "require_plan",
    "session_row", "session_user", "set_password", "start_session",
    "user_by_email", "verify_password",
]
