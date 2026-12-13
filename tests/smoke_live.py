#!/usr/bin/env python3
"""真机冒烟测试 — 直接打真实微信数据，验证「还能不能用」。

与 tests/test_render.py（离线单测，不需要微信）互补：这个脚本需要一个已
`wechat-cli init` 过的本机微信，微信升级后跑它，能一次性确认 12 个命令、
分页、时间过滤、类型过滤、渲染无 XML 泄漏、以及与旧版本的消息条数一致性。

用法:
    python tests/smoke_live.py                    # 默认用仓库内 .venv
    WECHAT_CLI=/path/to/wechat-cli python tests/smoke_live.py
    python tests/smoke_live.py --legacy /usr/local/bin/wechat-cli   # 额外做新旧对照
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BIN = ROOT / ".venv" / "bin" / "wechat-cli"

XML_LEAK_MARKERS = ("<?xml", "aeskey=", "<![CDATA[", "$username$", "$names$")

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
results: list[tuple[str, str, str]] = []


def cli(binary: str, *args: str, timeout: int = 180) -> tuple[int, str, str]:
    proc = subprocess.run([binary, *args], capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def check(name: str, fn):
    try:
        detail = fn()
        results.append((name, PASS, detail or ""))
    except SkipTest as exc:
        results.append((name, SKIP, str(exc)))
    except AssertionError as exc:
        results.append((name, FAIL, str(exc)))
    except Exception as exc:  # noqa: BLE001
        results.append((name, FAIL, f"{type(exc).__name__}: {exc}"))


class SkipTest(Exception):
    pass


def load_json(binary: str, *args: str) -> dict:
    rc, out, err = cli(binary, *args)
    assert rc == 0, f"退出码 {rc}: {err.strip()[:120]}"
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"输出不是合法 JSON: {exc}; 片段={out[:120]!r}") from exc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", default=os.environ.get("WECHAT_CLI", str(DEFAULT_BIN)))
    parser.add_argument("--legacy", default=None, help="旧版 wechat-cli 路径，用于条数一致性对照")
    parser.add_argument("--corpus", type=int, default=5, help="渲染扫描的会话数")
    args = parser.parse_args()
    binary = args.bin

    if not Path(binary).exists():
        print(f"找不到 CLI: {binary}")
        return 2

    # ---------- 0. 单元测试 ----------
    def unit_tests():
        py = str(ROOT / ".venv" / "bin" / "python")
        if not Path(py).exists():
            py = sys.executable
        proc = subprocess.run(
            [py, "-m", "unittest", "discover", "tests", "-q"],
            cwd=ROOT, capture_output=True, text=True,
        )
        assert proc.returncode == 0, (proc.stderr or proc.stdout).strip()[-300:]
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-1]
        return tail

    check("unit_tests", unit_tests)

    # ---------- 1. doctor ----------
    def doctor():
        data = load_json(binary, "doctor", "--format", "json")
        failed = [c for c in data["checks"] if c["status"] == "fail"]
        assert not failed, f"失败项: {failed}"
        return f'微信 {data["wechat"]["version"] or "?"}，summary={data["summary"]}'

    check("doctor", doctor)

    def doctor_no_sample():
        data = load_json(binary, "doctor", "--sample", "0")
        assert data["summary"] in ("ok", "warn")
        return "跳过抽样路径正常"

    check("doctor_no_sample", doctor_no_sample)

    # ---------- 2. 版本 / 命令注册 ----------
    def version():
        rc, out, _ = cli(binary, "--version")
        assert rc == 0 and "0.3.0" in out, out.strip()
        return out.strip()

    check("version", version)

    def command_surface():
        rc, out, _ = cli(binary, "--help")
        assert rc == 0
        expected = {
            "sessions", "history", "search", "contacts", "members", "stats",
            "export", "favorites", "unread", "new-messages", "doctor", "init",
        }
        missing = {c for c in expected if c not in out}
        assert not missing, f"缺少命令: {missing}"
        return f"{len(expected)} 个命令齐备"

    check("command_surface", command_surface)

    sessions = load_json(binary, "sessions", "--limit", "30")

    # ---------- 3. sessions ----------
    def sessions_shape():
        assert sessions, "会话列表为空"
        ts = [s["timestamp"] for s in sessions]
        assert ts == sorted(ts, reverse=True), "会话未按时间倒序"
        for s in sessions[:5]:
            assert {"chat", "username", "is_group", "last_message"} <= set(s), s
        return f"{len(sessions)} 个会话"

    check("sessions_json", sessions_shape)

    def sessions_text():
        rc, out, _ = cli(binary, "sessions", "--limit", "3", "--format", "text")
        assert rc == 0 and "最近" in out and len(out) > 20, out[:80]
        return "文本输出正常"

    check("sessions_text", sessions_text)

    # 挑样本：第一个群、第一个公众号、第一个普通单聊
    group = next((s for s in sessions if s["is_group"] and s["username"].endswith("@chatroom")), None)
    mp = next((s for s in sessions if s["username"].startswith("gh_")), None)
    direct = next(
        (s for s in sessions
         if not s["is_group"] and not s["username"].startswith(("gh_", "brand", "@"))),
        None,
    )
    if not group:
        print("没有可用群聊，无法继续")
        return 2

    # ---------- 4. history ----------
    def history_by_name():
        # 用显示名查询，验证同名消歧（历史上「Alex」会解析到没消息的人）
        data = load_json(binary, "history", direct["chat"], "--limit", "5")
        assert data["username"], "未解析出 username"
        assert data["messages"], "显示名查询无结果"
        return f'{direct["chat"]} -> {data["username"]}'

    check("history_by_display_name", history_by_name)

    def history_order_and_shape():
        data = load_json(binary, "history", group["username"], "--limit", "20")
        assert data["count"] == len(data["messages"]) <= 20
        times = [m[1:17] for m in data["messages"]]
        assert times == sorted(times), "消息未按时间升序"
        # 系统消息没有「发送者: 」前缀，只有普通消息有
        bad = [m for m in data["messages"]
               if not m.startswith("[") or m[17:19] != "] "]
        assert not bad, f"行格式异常: {bad[:1]}"
        return f'{data["count"]} 条，{times[0]} ~ {times[-1]}'

    check("history_order", history_order_and_shape)

    def history_pagination():
        # 翻页不变式：两页拼起来必须等于一次查 40 条的结果（按多重集比较）。
        # 注意不能直接比两页是否有相同文本——群聊里「吃饭了」这种短句同一分钟
        # 会有多条，渲染后本来就会重复。
        candidates = [s["username"] for s in sessions[:10]] or [group["username"]]
        checked, bad = 0, []
        for username in candidates:
            try:
                p1 = load_json(binary, "history", username, "--limit", "20", "--offset", "0")
                p2 = load_json(binary, "history", username, "--limit", "20", "--offset", "20")
                whole = load_json(binary, "history", username, "--limit", "40", "--offset", "0")
            except AssertionError:
                continue
            if len(whole["messages"]) < 40:
                continue  # 消息不足 40 条，翻页无意义
            checked += 1
            if sorted(p1["messages"] + p2["messages"]) != sorted(whole["messages"]):
                bad.append(username)
            assert p2["messages"][-1][:17] <= p1["messages"][0][:17], f"{username} 第二页未更旧"
        assert checked, "没有消息量足够测分页的会话"
        assert not bad, f"{len(bad)} 个会话两页合并与整页不一致: {bad}"
        return f"{checked} 个会话翻页与整页一致"

    check("history_pagination", history_pagination)

    def history_time_filter():
        today = datetime.now().strftime("%Y-%m-%d")
        data = load_json(binary, "history", group["username"], "--start-time", today, "--limit", "200")
        bad = [m for m in data["messages"] if not m.startswith(f"[{today}")]
        assert not bad, f"{len(bad)} 条越界，示例 {bad[:1]}"
        return f"今日 {data['count']} 条，全部在范围内"

    check("history_time_filter", history_time_filter)

    def history_type_filters():
        # 引用消息（49/57）按正文渲染，不带 [链接] 前缀，所以 link/file 允许两种形态
        expected_labels = {
            "text": None, "image": "[图片]", "voice": "[语音]", "video": "[视频]",
            "sticker": "[表情]", "location": "[位置]",
            "link": ("[链接", "[小程序", "↳ 回复"), "file": ("[文件", "↳ 回复"),
            "call": "[通话]", "system": "[系统]",
        }
        checked, skipped = [], []
        for type_name, label in expected_labels.items():
            data = load_json(binary, "history", group["username"], "--type", type_name, "--limit", "5")
            if not data["messages"]:
                skipped.append(type_name)
                continue
            if label:
                labels = (label,) if isinstance(label, str) else label
                bad = [m for m in data["messages"] if not any(x in m for x in labels)]
                assert not bad, f"{type_name} 标签不符: {bad[0][:80]}"
            checked.append(type_name)
        return f"验证 {len(checked)} 类，无数据 {len(skipped)} 类"

    check("history_type_filters", history_type_filters)

    # ---------- 5. search ----------
    def search_global():
        data = load_json(binary, "search", "我们", "--limit", "10")
        assert isinstance(data["results"], list)
        return f'{data["count"]} 条结果'

    check("search_global", search_global)

    def search_scoped():
        data = load_json(binary, "search", "的", "--chat", group["username"], "--limit", "5")
        assert all(group["username"] in r or "[" in r for r in data["results"]) or not data["results"]
        return f'{data["count"]} 条'

    check("search_scoped", search_scoped)

    # ---------- 6. contacts / members / stats ----------
    def contacts():
        data = load_json(binary, "contacts", "--query", "张")
        assert isinstance(data, list) and data, "联系人查询为空"
        return f"{len(data)} 个匹配"

    check("contacts", contacts)

    def members():
        data = load_json(binary, "members", group["username"])
        assert data["member_count"] > 0, data
        assert len(data["members"]) > 0, "成员列表为空"
        return f'{data["member_count"]} 人，群主 {data["owner"] or "?"}'

    check("members", members)

    def stats():
        data = load_json(binary, "stats", group["username"])
        assert data["total"] > 0, "统计总数为 0"
        assert sum(data["type_breakdown"].values()) == data["total"], "类型分布合计与总数不符"
        assert len(data["hourly"]) == 24, "小时分布不是 24 项"
        return f'{data["total"]} 条，{len(data["type_breakdown"])} 种类型'

    check("stats", stats)

    # ---------- 7. export / favorites / unread / new-messages ----------
    def export():
        with tempfile.TemporaryDirectory() as tmp:
            md = Path(tmp) / "a.md"
            txt = Path(tmp) / "a.txt"
            rc, _, err = cli(binary, "export", group["username"], "--limit", "10", "--output", str(md))
            assert rc == 0 and md.exists() and md.stat().st_size > 100, err[:100]
            rc, _, err = cli(binary, "export", group["username"], "--limit", "10",
                             "--format", "txt", "--output", str(txt))
            assert rc == 0 and txt.exists() and txt.stat().st_size > 50, err[:100]
            body = md.read_text(encoding="utf-8")
            assert not any(x in body for x in XML_LEAK_MARKERS), "导出内容含原始 XML"
            return f'md {md.stat().st_size}B / txt {txt.stat().st_size}B'

    check("export", export)

    def favorites():
        data = load_json(binary, "favorites", "--limit", "5")
        assert data["count"] == len(data["favorites"]), "count 与列表长度不一致"
        return f'{data["count"]} 条收藏'

    check("favorites", favorites)

    def unread():
        data = load_json(binary, "unread")
        assert isinstance(data, list), "unread 未返回列表"
        return f"{len(data)} 个未读"

    check("unread", unread)

    def new_messages():
        data = load_json(binary, "new-messages")
        assert "messages" in data, data
        return f'{len(data["messages"])} 条增量'

    check("new_messages", new_messages)

    # ---------- 8. 渲染专项：全语料扫 XML 泄漏 ----------
    def render_scan():
        scanned = leaked = 0
        samples = []
        for s in sessions[: args.corpus]:
            try:
                data = load_json(binary, "history", s["username"], "--limit", "200")
            except AssertionError:
                continue
            for m in data["messages"]:
                scanned += 1
                if any(x in m for x in XML_LEAK_MARKERS):
                    leaked += 1
                    if len(samples) < 3:
                        samples.append(m[:100])
        assert scanned > 0, "没有扫到任何消息"
        assert leaked == 0, f"{leaked}/{scanned} 条残留 XML，示例 {samples}"
        return f"{scanned} 条消息，0 泄漏"

    check("render_scan", render_scan)

    def render_media():
        data = load_json(binary, "history", group["username"], "--type", "image",
                         "--limit", "3", "--media")
        if not data["messages"]:
            raise SkipTest("该会话无图片")
        assert any("/" in m for m in data["messages"]), "未解析出媒体路径"
        return data["messages"][0][:90]

    check("render_media", render_media)

    # ---------- 9. 异常输入要优雅 ----------
    def graceful_errors():
        for argv in (("history", "绝对不存在的会话XYZ"), ("members", "wxid_nonexistent")):
            rc, out, err = cli(binary, *argv)
            combined = out + err
            assert "Traceback" not in combined, f"{argv} 抛了异常"
            assert ("找不到" in combined) or ("不是" in combined), combined[:120]
        return "未知会话/非群聊均给出提示，无 traceback"

    check("graceful_errors", graceful_errors)

    # ---------- 10. 与旧版本条数一致性 ----------
    if args.legacy and Path(args.legacy).exists():
        def parity():
            mismatched, compared, skipped = [], 0, []
            for s in sessions[:6]:
                username = s["username"]
                if username.startswith("@placeholder") or username == "brandsessionholder":
                    skipped.append(username)  # 旧版解析不了的虚拟会话
                    continue
                rc_old, out_old, _ = cli(args.legacy, "history", username, "--limit", "100")
                if rc_old != 0:
                    skipped.append(username)
                    continue
                old = json.loads(out_old)
                new = load_json(binary, "history", username, "--limit", "100")
                compared += 1
                if old["count"] != new["count"]:
                    mismatched.append((s["chat"], old["count"], new["count"]))
            assert compared, "没有可对照的会话"
            assert not mismatched, f"条数不一致: {mismatched}"
            return f"{compared} 个会话新旧条数一致（跳过 {len(skipped)} 个虚拟会话）"

        check("legacy_parity", parity)

    # ---------- 输出 ----------
    width = max(len(n) for n, _, _ in results) + 2
    print()
    for name, status, detail in results:
        marker = {"PASS": "✅", "FAIL": "❌", "SKIP": "⏭"}[status]
        print(f"{marker} {name.ljust(width)} {detail}")
    failed = [r for r in results if r[1] == FAIL]
    print(f"\n{len(results) - len(failed)}/{len(results)} 通过"
          + (f"，{len(failed)} 项失败" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
