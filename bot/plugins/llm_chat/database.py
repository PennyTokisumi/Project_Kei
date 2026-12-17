"""LLM Chat 插件 — 数据库管理"""

from datetime import datetime, timedelta, timezone

from utils.db import get_conn as _get_conn


_BEIJING_TZ = timezone(timedelta(hours=8))
_SQL_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def _beijing_now() -> datetime:
    """当前北京时间（测试可 monkeypatch 此函数固定时间）"""
    return datetime.now(_BEIJING_TZ)


def _beijing_day_utc_bounds(
    days_ago: int = 0,
    now_cst: datetime | None = None,
) -> tuple[str, str]:
    """返回北京自然日对应的 UTC 半开区间，格式与 SQLite CURRENT_TIMESTAMP 一致。

    SQLite 的 created_at 存的是 UTC；「今日/昨日」必须按北京时间的自然日统计，
    再换算成 UTC 边界，否则每天 00:00–08:00 会查错日期。
    """
    if now_cst is None:
        now_cst = _beijing_now()
    elif now_cst.tzinfo is None:
        now_cst = now_cst.replace(tzinfo=_BEIJING_TZ)
    else:
        now_cst = now_cst.astimezone(_BEIJING_TZ)

    day_start = (now_cst - timedelta(days=days_ago)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    day_end = day_start + timedelta(days=1)
    return (
        day_start.astimezone(timezone.utc).strftime(_SQL_DATETIME_FORMAT),
        day_end.astimezone(timezone.utc).strftime(_SQL_DATETIME_FORMAT),
    )


def _beijing_month_utc_bounds(
    now_cst: datetime | None = None,
) -> tuple[str, str]:
    """返回北京当前自然月对应的 UTC 半开区间，供月度用量/估算账单使用"""
    if now_cst is None:
        now_cst = _beijing_now()
    elif now_cst.tzinfo is None:
        now_cst = now_cst.replace(tzinfo=_BEIJING_TZ)
    else:
        now_cst = now_cst.astimezone(_BEIJING_TZ)

    month_start = now_cst.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if month_start.month == 12:
        next_month = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month = month_start.replace(month=month_start.month + 1)
    return (
        month_start.astimezone(timezone.utc).strftime(_SQL_DATETIME_FORMAT),
        next_month.astimezone(timezone.utc).strftime(_SQL_DATETIME_FORMAT),
    )


def _ensure_token_usage_cache_columns(conn):
    """幂等迁移：给旧库的 llm_token_usage 补上缓存命中相关列

    旧版本建表时没有 cache_hit_tokens / cache_miss_tokens。
    这里先用 PRAGMA table_info 读出已有列，只对缺失的列执行 ALTER TABLE，
    因此重复调用不会报 "duplicate column name"。
    """
    existing = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(llm_token_usage)").fetchall()
    }
    for column in ("cache_hit_tokens", "cache_miss_tokens"):
        if column not in existing:
            conn.execute(
                f"ALTER TABLE llm_token_usage ADD COLUMN {column} INTEGER DEFAULT 0"
            )


def init_llm_db():
    """初始化 LLM 相关表"""
    conn = _get_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS llm_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER DEFAULT 0,
            content TEXT NOT NULL,
            importance REAL DEFAULT 0.5,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # 兼容旧表
    try:
        conn.execute("ALTER TABLE llm_memory ADD COLUMN group_id INTEGER DEFAULT 0")
    except Exception:
        pass
    conn.execute("""
        CREATE TABLE IF NOT EXISTS llm_token_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER,
            model TEXT NOT NULL,
            prompt_tokens INTEGER DEFAULT 0,
            completion_tokens INTEGER DEFAULT 0,
            cache_hit_tokens INTEGER DEFAULT 0,
            cache_miss_tokens INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # 旧库补列（幂等）
    _ensure_token_usage_cache_columns(conn)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS llm_short_term (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            sender TEXT DEFAULT '',
            content TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()


# ─── 长期记忆 ────────────────────────────────────────

_mem_cache: list[dict] | None = None


def _invalidate_cache():
    """写操作后失效缓存"""
    global _mem_cache
    _mem_cache = None


def get_mem_cache() -> list[dict]:
    """获取记忆缓存，首次调用从 DB 加载"""
    global _mem_cache
    if _mem_cache is None:
        _mem_cache = get_existing_memories()
    return _mem_cache


def save_memory(content: str, importance: float = 0.5):
    """保存长期记忆（全全局）"""
    conn = _get_conn()
    conn.execute(
        "INSERT INTO llm_memory (content, importance) VALUES (?, ?)",
        (content, importance),
    )
    conn.commit()
    _invalidate_cache()


def search_memory(query: str, limit: int = 8) -> list[str]:
    """关键词搜索"""
    conn = _get_conn()
    words = query.split()
    if not words:
        rows = conn.execute(
            "SELECT content FROM llm_memory ORDER BY importance DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        conditions = " OR ".join(["content LIKE ?" for _ in words])
        params = [f"%{w}%" for w in words]
        rows = conn.execute(
            f"SELECT content FROM llm_memory WHERE {conditions} "
            f"ORDER BY importance DESC, id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
    return [r["content"] for r in rows]


def get_all_memories(limit: int = 10) -> list[str]:
    """获取最近的重要记忆（limit=0 表示全部）"""
    conn = _get_conn()
    if limit > 0:
        rows = conn.execute(
            "SELECT content FROM llm_memory ORDER BY importance DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT content FROM llm_memory ORDER BY importance DESC, id DESC"
        ).fetchall()
    return [r["content"] for r in rows]


def get_locked_memories(limit: int = 20) -> list[str]:
    """importance >= 1.0 的锁定记忆（不可被自动整理改动）

    这类通常是必须长期稳定的事实（生日、关系、承诺等）。
    单独取一份，避免它们挤占可整理记忆的上下文名额。
    """
    conn = _get_conn()
    rows = conn.execute(
        "SELECT content FROM llm_memory WHERE importance >= 1.0 "
        "ORDER BY importance DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [r["content"] for r in rows]


def get_fact_memories(limit: int = 30) -> list[str]:
    """importance < 1.0 的可整理记忆，按重要性 + 新近度取

    v2.1.8 起与 get_locked_memories() 分开取：
    原先一律 `ORDER BY importance DESC LIMIT 40`，锁定条目一多就会把
    这些近期、具体的事实类记忆全部挤出上下文。
    """
    conn = _get_conn()
    rows = conn.execute(
        "SELECT content FROM llm_memory WHERE importance < 1.0 "
        "ORDER BY importance DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [r["content"] for r in rows]


def get_existing_memories() -> list[dict]:
    """获取所有现有记忆（供去重用）"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT id, group_id, content, importance FROM llm_memory"
    ).fetchall()
    return [{"id": r["id"], "group_id": r["group_id"],
             "content": r["content"], "importance": r["importance"]} for r in rows]


def update_memory(memory_id: int, content: str, importance: float):
    """更新记忆内容和重要性"""
    conn = _get_conn()
    conn.execute(
        "UPDATE llm_memory SET content=?, importance=? WHERE id=?",
        (content, importance, memory_id),
    )
    conn.commit()
    _invalidate_cache()


def delete_memory_by_keyword(keyword: str):
    """按关键词删除记忆（imp >= 1.0 的保护）"""
    conn = _get_conn()
    conn.execute(
        "DELETE FROM llm_memory WHERE content LIKE ? AND importance < 1.0",
        (f"%{keyword}%",),
    )
    conn.commit()
    _invalidate_cache()
    _renumber_memories(conn)


def delete_memory_by_id(mid: int):
    """按 ID 删除记忆（无保护，仅指令使用）"""
    conn = _get_conn()
    conn.execute("DELETE FROM llm_memory WHERE id=?", (mid,))
    conn.commit()
    _invalidate_cache()
    _renumber_memories(conn)


def update_memory_content(mid: int, content: str):
    """更新记忆内容"""
    conn = _get_conn()
    conn.execute("UPDATE llm_memory SET content=? WHERE id=?", (content, mid))
    conn.commit()
    _invalidate_cache()


def update_memory_imp(mid: int, imp: float):
    """更新记忆重要性"""
    conn = _get_conn()
    conn.execute("UPDATE llm_memory SET importance=? WHERE id=?", (imp, mid))
    conn.commit()
    _invalidate_cache()


def _renumber_memories(conn=None):
    """重整 ID 为连续编号"""
    if conn is None:
        conn = _get_conn()
    rows = conn.execute("SELECT id FROM llm_memory ORDER BY id").fetchall()
    for i, row in enumerate(rows, 1):
        if row["id"] != i:
            conn.execute("UPDATE llm_memory SET id=? WHERE id=?", (i, row["id"]))
    # 重置自增起点并与重排一起原子提交
    max_id = conn.execute("SELECT MAX(id) FROM llm_memory").fetchone()[0] or 0
    conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='llm_memory'", (max_id,))
    conn.commit()


def cleanup_memory(max_count: int = 500):
    """清理过旧记忆"""
    conn = _get_conn()
    count = conn.execute("SELECT COUNT(*) FROM llm_memory").fetchone()[0]
    if count > max_count:
        conn.execute(
            "DELETE FROM llm_memory WHERE id NOT IN "
            "(SELECT id FROM llm_memory ORDER BY id DESC LIMIT ?)",
            (max_count,),
        )
        conn.commit()
        _invalidate_cache()
        _renumber_memories(conn)


# ─── 记忆整理 ──────────────────────────────────────────

def get_memory_count() -> int:
    """记忆总数"""
    conn = _get_conn()
    return conn.execute("SELECT COUNT(*) FROM llm_memory").fetchone()[0]


def get_tidyable_memories() -> list[dict]:
    """获取可整理的记忆（importance < 1.0，受保护的不返回）"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT id, content, importance FROM llm_memory WHERE importance < 1.0 ORDER BY id"
    ).fetchall()
    return [{"id": r["id"], "content": r["content"], "importance": r["importance"]} for r in rows]


def replace_memories(new_items: list[tuple[str, float]]):
    """删除所有 imp < 1.0 的记忆，插入新列表，重新编号"""
    conn = _get_conn()
    conn.execute("DELETE FROM llm_memory WHERE importance < 1.0")
    for content, imp in new_items:
        conn.execute(
            "INSERT INTO llm_memory (content, importance) VALUES (?, ?)",
            (content, imp),
        )
    conn.commit()
    _invalidate_cache()
    _renumber_memories(conn)


# ─── Token 用量 ──────────────────────────────────────

def log_token_usage(model: str, prompt_tokens: int, completion_tokens: int,
                    group_id: int = 0, cache_hit_tokens: int = 0,
                    cache_miss_tokens: int = 0):
    """记录一次 API 调用的 token 用量

    cache_hit_tokens / cache_miss_tokens 是 DeepSeek 前缀缓存的命中/未命中数，
    默认为 0，保证旧的 3 参数调用方式（以及没有缓存字段的供应商）依然可用。
    """
    conn = _get_conn()
    conn.execute(
        "INSERT INTO llm_token_usage "
        "(group_id, model, prompt_tokens, completion_tokens, "
        "cache_hit_tokens, cache_miss_tokens) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (group_id, model, prompt_tokens, completion_tokens,
         cache_hit_tokens, cache_miss_tokens),
    )
    conn.commit()


def _usage_where_clause(
    bounds: tuple[str, str] | None = None,
    model_prefix: str | None = None,
) -> tuple[str, tuple]:
    """构造 llm_token_usage 查询的 WHERE 子句与参数（支持按时间区间 + 模型前缀过滤）"""
    clauses: list[str] = []
    args: list = []
    if bounds is not None:
        clauses.append("created_at >= ? AND created_at < ?")
        args.extend(bounds)
    prefix = (model_prefix or "").strip().lower()
    if prefix:
        clauses.append("LOWER(model) LIKE ?")
        args.append(f"{prefix}%")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, tuple(args)


def _query_usage_summary(
    bounds: tuple[str, str] | None = None,
    model_prefix: str | None = None,
) -> dict:
    conn = _get_conn()
    where, args = _usage_where_clause(bounds, model_prefix)
    row = conn.execute(
        "SELECT COALESCE(SUM(prompt_tokens),0) AS p, "
        "COALESCE(SUM(completion_tokens),0) AS c, "
        "COALESCE(SUM(cache_hit_tokens),0) AS ch, "
        "COALESCE(SUM(cache_miss_tokens),0) AS cm, "
        "COUNT(*) AS n "
        f"FROM llm_token_usage{where}",
        args,
    ).fetchone()
    return {"prompt": row["p"], "completion": row["c"],
            "cache_hit": row["ch"], "cache_miss": row["cm"],
            "calls": row["n"]}


def get_usage_today(model_prefix: str | None = None) -> dict:
    """查询今日 token 用量汇总（可选按 model_prefix 如 'deepseek' / 'gemini' 过滤）"""
    return _query_usage_summary(_beijing_day_utc_bounds(0), model_prefix)


def get_usage_yesterday(model_prefix: str | None = None) -> dict:
    """查询昨日 token 用量（可选按 model_prefix 过滤）"""
    return _query_usage_summary(_beijing_day_utc_bounds(1), model_prefix)


def get_usage_month(model_prefix: str | None = None) -> dict:
    """查询本月（北京时间自然月）token 用量（可选按 model_prefix 过滤）"""
    return _query_usage_summary(_beijing_month_utc_bounds(), model_prefix)


def get_usage_total(model_prefix: str | None = None) -> dict:
    """查询累计 token 用量（可选按 model_prefix 过滤）"""
    return _query_usage_summary(None, model_prefix)


def get_usage_rows(period: str = "today", model_prefix: str | None = None) -> list:
    """返回指定周期的**原始用量行**，供逐条计价使用

    为什么不能只查聚合值：DeepSeek 高峰/低谷单价差 2 倍，且不同模型单价不同，
    而「今日/昨日/本月/累计」是跨时段/跨模型的合计，必须拿到每条的 `model` 与
    `created_at` 才能逐条精确计价。`created_at` 由 SQLite 的 `CURRENT_TIMESTAMP`
    写入，是 **UTC**；日期筛选按北京时间自然日/月换算成 UTC 半开区间。

    period: "today" / "yesterday" / "month" / "total"
    model_prefix: 可选模型前缀过滤，如 "deepseek" / "gemini"
    """
    conn = _get_conn()
    cols = ("model, prompt_tokens, completion_tokens, "
            "cache_hit_tokens, cache_miss_tokens, created_at")
    if period == "today":
        bounds = _beijing_day_utc_bounds(0)
    elif period == "yesterday":
        bounds = _beijing_day_utc_bounds(1)
    elif period == "month":
        bounds = _beijing_month_utc_bounds()
    else:
        bounds = None
    where, args = _usage_where_clause(bounds, model_prefix)
    return conn.execute(f"SELECT {cols} FROM llm_token_usage{where}", args).fetchall()


# ─── 短期记忆持久化 ──────────────────────────────────


def save_short_term(group_id: int, role: str, sender: str, content: str):
    """保存一条短期对话"""
    conn = _get_conn()
    conn.execute(
        "INSERT INTO llm_short_term (group_id, role, sender, content) VALUES (?, ?, ?, ?)",
        (group_id, role, sender, content),
    )
    conn.commit()


def load_short_term(group_id: int, limit: int = 30) -> list[dict]:
    """加载某群最近 N 条短期对话（按时间正序返回）"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT role, sender, content FROM llm_short_term "
        "WHERE group_id=? ORDER BY id DESC LIMIT ?",
        (group_id, limit),
    ).fetchall()
    return [{"role": r["role"], "sender": r["sender"], "content": r["content"]}
            for r in reversed(rows)]


def cleanup_short_term(group_id: int, max_count: int = 30):
    """每个群只保留最近 max_count 条短期对话"""
    conn = _get_conn()
    count = conn.execute(
        "SELECT COUNT(*) FROM llm_short_term WHERE group_id=?", (group_id,)
    ).fetchone()[0]
    if count > max_count:
        excess = count - max_count
        conn.execute(
            "DELETE FROM llm_short_term WHERE id IN "
            "(SELECT id FROM llm_short_term WHERE group_id=? ORDER BY id ASC LIMIT ?)",
            (group_id, excess),
        )
        conn.commit()


def load_all_short_term_groups(limit_per_group: int = 15) -> dict[int, list[dict]]:
    """加载所有群的短期记忆，每组最多 limit_per_group 条（取最新）"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT group_id, role, sender, content FROM llm_short_term ORDER BY id DESC"
    ).fetchall()
    result: dict[int, list[dict]] = {}
    counts: dict[int, int] = {}
    for r in rows:
        gid = r["group_id"]
        if gid not in result:
            result[gid] = []
            counts[gid] = 0
        if counts[gid] < limit_per_group:
            result[gid].append({
                "role": r["role"],
                "sender": r["sender"],
                "content": r["content"],
            })
            counts[gid] += 1
    # 反转回时间正序
    for gid in result:
        result[gid].reverse()
    return result
