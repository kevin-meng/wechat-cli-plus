"""doctor 命令 — 微信升级后的兼容性自检。

只读：不写微信数据、不改 config，只做「能不能解密 / 能不能读到 / 渲染有没有漏 XML」三类检查。
"""

import os
import plistlib
import sqlite3
from contextlib import closing

import click

from ..core.contacts import get_contact_names
from ..core.messages import (
    decompress_content,
    find_msg_db_keys,
    format_msg_type,
)
from ..output.formatter import output

# 已知需要专门渲染的消息类型；出现未覆盖类型时只是提示，不算失败
_KNOWN_BASE_TYPES = {1, 3, 34, 42, 43, 47, 48, 49, 50, 66, 10000, 10002}

_MAC_PLIST = "/Applications/WeChat.app/Contents/Info.plist"
_MAC_PLIST_ALT = "/Applications/微信.app/Contents/Info.plist"


def _detect_wechat_version():
    for path in (_MAC_PLIST, _MAC_PLIST_ALT):
        if os.path.exists(path):
            try:
                with open(path, "rb") as f:
                    info = plistlib.load(f)
                return {
                    "version": info.get("CFBundleShortVersionString", ""),
                    "build": str(info.get("CFBundleVersion", "")),
                    "source": path,
                }
            except Exception:
                continue
    return {"version": "", "build": "", "source": ""}


def _check(name, status, detail):
    return {"name": name, "status": status, "detail": detail}


def _decrypt_probe(cache, rel_key):
    path = cache.get(rel_key)
    if not path:
        return None
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        return path
    except sqlite3.Error:
        return None


def _sample_render_check(app, sample):
    """抽样最近的会话，检查渲染结果里是否还残留原始 XML（aeskey 泄露 / 可读性）。"""
    names = get_contact_names(app.cache, app.decrypted_dir)
    path = app.cache.get(os.path.join("session", "session.db"))
    if not path:
        return None

    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT username FROM SessionTable WHERE last_timestamp > 0 "
            "ORDER BY last_timestamp DESC LIMIT ?",
            (max(1, sample // 20),),
        ).fetchall()

    from ..core.messages import _build_history_line, _load_name2id_maps, resolve_chat_context

    checked = 0
    dirty = []
    unknown_types = {}
    for (username,) in rows:
        ctx = resolve_chat_context(username, app.msg_db_keys, app.cache, app.decrypted_dir)
        if not ctx or not ctx.get("message_tables"):
            continue
        table = ctx["message_tables"][0]
        with closing(sqlite3.connect(table["db_path"])) as conn:
            id_to_username = _load_name2id_maps(conn)
            try:
                msgs = conn.execute(
                    f"SELECT local_id, local_type, create_time, real_sender_id, "
                    f"message_content, WCDB_CT_message_content FROM [{table['table_name']}] "
                    f"ORDER BY create_time DESC LIMIT 20"
                ).fetchall()
            except sqlite3.Error:
                continue
        for row in msgs:
            local_id, local_type, create_time, real_sender_id, content, ct = row
            raw = decompress_content(content, ct) or ""
            sender, text = _build_history_line(
                row, ctx, names, id_to_username, app.display_name_fn
            )
            checked += 1
            if "<?xml" in text or "aeskey=" in text or "<![CDATA[" in text:
                dirty.append({
                    "chat": ctx["display_name"],
                    "time": create_time,
                    "type": format_msg_type(local_type),
                    "preview": text[:80],
                })
            base = local_type & 0xFFFFFFFF
            if base not in _KNOWN_BASE_TYPES:
                unknown_types[base] = unknown_types.get(base, 0) + 1
    return {"checked": checked, "dirty": dirty, "unknown_types": unknown_types}


@click.command("doctor")
@click.option("--sample", default=60, help="抽样检查的消息条数（0 表示跳过渲染自检）")
@click.option("--format", "fmt", default="json", type=click.Choice(["json", "text"]), help="输出格式")
@click.pass_context
def doctor(ctx, sample, fmt):
    """自检：微信版本 / 密钥 / 解密 / 渲染兼容性

    \b
    示例:
      wechat-cli doctor                 # 完整自检
      wechat-cli doctor --sample 0      # 只查密钥与解密，不抽样消息
      wechat-cli doctor --format text   # 人读版
    """
    app = ctx.obj
    checks = []
    wx = _detect_wechat_version()

    if wx["version"]:
        checks.append(_check("wechat_version", "ok", f"{wx['version']} (build {wx['build']})"))
    else:
        checks.append(_check("wechat_version", "warn", "未识别到微信版本（可能不在 /Applications 或非 macOS）"))

    db_dir = app.db_dir
    if os.path.isdir(db_dir):
        subdirs = sorted(
            d for d in os.listdir(db_dir) if os.path.isdir(os.path.join(db_dir, d))
        )
        required = {"message", "session", "contact"}
        missing = sorted(required - set(subdirs))
        status = "warn" if missing else "ok"
        checks.append(_check(
            "db_storage", status,
            f"{len(subdirs)} 个子目录" + (f"，缺 {', '.join(missing)}" if missing else ""),
        ))
    else:
        checks.append(_check("db_storage", "fail", f"目录不存在: {db_dir}"))

    checks.append(_check("keys", "ok" if app.all_keys else "fail", f"已加载 {len(app.all_keys)} 个 db 密钥"))

    shards = find_msg_db_keys(app.all_keys)
    if not shards:
        checks.append(_check("message_shards", "fail", "没有发现 message_N.db 密钥"))
    else:
        ok = 0
        for rel_key in shards:
            if _decrypt_probe(app.cache, rel_key):
                ok += 1
        status = "ok" if ok == len(shards) else ("warn" if ok else "fail")
        checks.append(_check("message_shards", status, f"{ok}/{len(shards)} 个消息库可解密"))

    for label, rel in (("contact_db", ("contact", "contact.db")), ("session_db", ("session", "session.db"))):
        checks.append(_check(
            label,
            "ok" if _decrypt_probe(app.cache, os.path.join(*rel)) else "fail",
            "可解密" if _decrypt_probe(app.cache, os.path.join(*rel)) else "无法解密",
        ))

    # 最近 24 小时是否有新消息进来（判断「新版微信还在不在写库」）
    session_path = app.cache.get(os.path.join("session", "session.db"))
    recent = {"sessions": 0, "latest": ""}
    if session_path:
        try:
            with closing(sqlite3.connect(session_path)) as conn:
                ts = conn.execute("SELECT MAX(last_timestamp) FROM SessionTable").fetchone()[0] or 0
                recent["latest"] = ts
                if ts:
                    from datetime import datetime, timedelta
                    cutoff = int((datetime.now() - timedelta(hours=24)).timestamp())
                    recent["sessions"] = conn.execute(
                        "SELECT COUNT(*) FROM SessionTable WHERE last_timestamp >= ?", (cutoff,)
                    ).fetchone()[0]
        except sqlite3.Error:
            pass
    checks.append(_check(
        "recent_activity",
        "ok" if recent["sessions"] else "warn",
        f"近 24h 活跃会话 {recent['sessions']} 个",
    ))

    render = None
    if sample and sample > 0:
        render = _sample_render_check(app, sample)
        if render is None:
            checks.append(_check("render", "warn", "无法读取 session.db，跳过渲染自检"))
        else:
            dirty = len(render["dirty"])
            status = "ok" if dirty == 0 else "warn"
            checks.append(_check(
                "render", status,
                f"抽样 {render['checked']} 条，残留 XML {dirty} 条"
                + ("，" + "、".join(f"type={k}" for k in render["unknown_types"]) if render["unknown_types"] else ""),
            ))

    failed = [c for c in checks if c["status"] == "fail"]
    warned = [c for c in checks if c["status"] == "warn"]
    summary = "ok" if not failed and not warned else ("fail" if failed else "warn")

    payload = {
        "summary": summary,
        "wechat": wx,
        "checks": checks,
        "dirty_samples": (render or {}).get("dirty", [])[:5],
    }

    if fmt == "json":
        output(payload, "json")
    else:
        icon = {"ok": "[OK]", "warn": "[WARN]", "fail": "[FAIL]"}
        lines = [f"微信版本: {wx['version'] or '未知'} (build {wx['build'] or '-'})", ""]
        for c in checks:
            lines.append(f"{icon[c['status']]} {c['name']}: {c['detail']}")
        if (render or {}).get("dirty"):
            lines.append("")
            lines.append("残留 XML 的样本:")
            for d in render["dirty"][:5]:
                lines.append(f"  - [{d['type']}] {d['preview']}")
        lines.append("")
        lines.append(f"结论: {summary}")
        output("\n".join(lines), "text")

    if summary == "fail":
        ctx.exit(1)
