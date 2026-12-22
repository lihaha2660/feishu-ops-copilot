"""Command line entry point: web demo, terminal demo, ask, and optional Feishu."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import webbrowser
from typing import Sequence

from .cards import render_markdown
from .feishu_bot import FeishuBot
from .runtime import build_runtime, load_dotenv, split_csv
from .server import DEMO_SCENARIOS, create_server

AGENT_CHOICES = ["demo", "claude", "openai"]


def _configure_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _print_reply(reply: object, *, show_trace: bool = True) -> None:
    from .copilot import CopilotReply

    assert isinstance(reply, CopilotReply)
    if reply.card is not None:
        print(render_markdown(reply.card))
        if show_trace:
            print("\n调查轨迹")
            for step in reply.steps:
                badge = "OK" if step.status == "ok" else "ERR"
                extra = f" · 脱敏 {step.redactions} 处" if step.redactions else ""
                print(f"  [{badge}] {step.step}. {step.title} · {step.duration_ms}ms{extra}\n       {step.summary}")
        print(f"\nmeta: mode={reply.mode} duration={reply.duration_ms}ms redactions={reply.redactions}")
    elif reply.message:
        print(f"已拦截（{reply.reason_code}）：{reply.message}")


def _cmd_demo(args: argparse.Namespace) -> int:
    mode = args.agent or "demo"
    with build_runtime(agent_mode=mode, rate_limit=1000, daily_quota=1000) as runtime:
        print(f"OpsCopilot 演示 · agent={mode} · 全部数据均为运行时生成的合成数据")
        for index, scenario in enumerate(DEMO_SCENARIOS, 1):
            print("\n" + "=" * 72)
            print(f"[{index}/{len(DEMO_SCENARIOS)}] 提问：{scenario['prompt']}")
            print("-" * 72)
            reply = runtime.service.ask(
                scenario["prompt"],
                chat_id="demo-chat",
                user_id="demo-user",
                session_id=f"cli-demo-{scenario['id']}",
            )
            _print_reply(reply)
    return 0


def _cmd_ask(args: argparse.Namespace) -> int:
    mode = args.agent or os.getenv("OPSCOPILOT_AGENT", "demo")
    with build_runtime(agent_mode=mode, rate_limit=1000, daily_quota=1000) as runtime:
        reply = runtime.service.ask(
            args.question,
            chat_id="demo-chat",
            user_id="demo-user",
            session_id=args.session or "cli-ask",
        )
        if args.json:
            print(json.dumps(reply.to_dict(), ensure_ascii=False, indent=2))
        else:
            _print_reply(reply, show_trace=not args.no_trace)
    return 0


def _cmd_web(args: argparse.Namespace) -> int:
    mode = args.agent or os.getenv("OPSCOPILOT_AGENT", "demo")
    with build_runtime(agent_mode=mode) as runtime:
        server = create_server(runtime.service, args.host, args.port)
        url = f"http://{args.host}:{server.server_address[1]}"
        print(f"OpsCopilot local demo: {url}")
        print(f"Agent mode: {runtime.service.agent.name} ({runtime.service.agent.label})")
        print("本演示仅绑定本地地址，使用合成数据；按 Ctrl+C 结束。")
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping…")
        finally:
            server.server_close()
    return 0


def _cmd_feishu(args: argparse.Namespace) -> int:
    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    if not app_id or not app_secret:
        raise ValueError("请设置 FEISHU_APP_ID 与 FEISHU_APP_SECRET。")
    chats = split_csv(os.getenv("FEISHU_ALLOWED_CHAT_IDS"))
    users = split_csv(os.getenv("FEISHU_ALLOWED_USER_IDS"))
    admins = split_csv(os.getenv("FEISHU_ADMIN_USER_IDS"))
    if not chats or not users:
        raise ValueError("FEISHU_ALLOWED_CHAT_IDS 与 FEISHU_ALLOWED_USER_IDS 都不能为空（fail-closed）。")
    mode = args.agent or os.getenv("OPSCOPILOT_AGENT", "claude")
    try:
        rate_limit = int(os.getenv("OPSCOPILOT_RATE_LIMIT", "12"))
        quota = int(os.getenv("OPSCOPILOT_DAILY_QUOTA", "100"))
    except ValueError as exc:
        raise ValueError("OPSCOPILOT_RATE_LIMIT / OPSCOPILOT_DAILY_QUOTA 必须是整数。") from exc
    with build_runtime(
        agent_mode=mode,
        allowed_chat_ids=chats,
        allowed_user_ids=users,
        admin_user_ids=admins,
        rate_limit=rate_limit,
        daily_quota=quota,
        db_dir=os.getenv("OPSCOPILOT_DB_DIR") or ".opscopilot-runtime",
    ) as runtime:
        bot = FeishuBot(runtime.service, app_id, app_secret)
        bot.run()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="opscopilot",
        description="只读、可审计的飞书值班排查助手（公开发布版）",
    )
    sub = parser.add_subparsers(dest="command")

    demo = sub.add_parser("demo", help="在终端运行全部离线演示剧本")
    demo.add_argument("--agent", choices=AGENT_CHOICES, help="默认 demo；claude 需已登录的 Claude Code CLI，openai 需模型环境变量")
    demo.set_defaults(func=_cmd_demo)

    ask = sub.add_parser("ask", help="向机器人提一个问题")
    ask.add_argument("question")
    ask.add_argument("--agent", choices=AGENT_CHOICES, help="覆盖 OPSCOPILOT_AGENT")
    ask.add_argument("--session", help="多轮会话 ID")
    ask.add_argument("--json", action="store_true", help="输出完整 JSON 响应")
    ask.add_argument("--no-trace", action="store_true", help="不打印工具轨迹")
    ask.set_defaults(func=_cmd_ask)

    web = sub.add_parser("web", help="启动本地交互式演示界面（默认 http://127.0.0.1:8765）")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--agent", choices=AGENT_CHOICES, help="覆盖 OPSCOPILOT_AGENT")
    web.add_argument("--open", action="store_true", help="启动后尝试打开默认浏览器")
    web.set_defaults(func=_cmd_web)

    feishu = sub.add_parser("feishu", help="通过飞书长连接接入（需要 lark-oapi 与真实应用凭证）")
    feishu.add_argument("--agent", choices=AGENT_CHOICES, help="默认读取 OPSCOPILOT_AGENT，未设置则 claude")
    feishu.set_defaults(func=_cmd_feishu)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdout()
    load_dotenv()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args))
    except ValueError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"运行环境错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
