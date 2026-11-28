# 监控主机上的无人值守任务只生成 SQL 文件，不写库。列出前经 ssh 自动把监控主机 state/pending_sql/ 里待执行的文件
# 拉回第一个目录（自托管 Firecrawl 故障期间生成的文件不列出，见 utils.pending_sql.FIRECRAWL_OUTAGES）。
# --apply 用钥匙串中的可写令牌经托管 Supabase MCP 的 execute_sql 按文件名顺序执行，文件自身报错的移入
# rejected/ 并继续，只读令牌或非 SQL 报错时停止（见 utils.pending_sql_apply）。定时发现批次的文件先审阅计划，
# --apply 跳过它们。--auto-review 按规则分类（空写入可 auto_apply，其余 human 或 reject_and_replan），默认不执行；--apply-auto 只执行 auto_apply，闸门与 --apply-reviewed 相同。 人工通过后仍可用 --apply-reviewed 按文件名执行。
# --mark-applied 把文件移入 applied/，拉回的文件同时在监控主机上移入 applied/，下一次 monitor 运行时事件即完成。
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from utils.monitor_host import BASE, HOST, mark_applied_remote, pull_pending
from utils.pending_sql import list_pending, mark_applied
from utils.launchd_agents import install_plist, load_agent
from utils.pending_sql_apply import (LAUNCHD_LABEL, apply_pulled, approved, automatic, is_discovery_sql,
                                    keychain_token, reject_pulled, reviewed, supabase_session)
from utils.discovery_sql_review import auto_apply_contents, format_decisions, peer_queue_files, review_files
from utils.pipeline_run import PROJECT_ROOT

DEFAULT_STATE_DIRS = (
    PROJECT_ROOT / "output" / "self_hosted_monitor_state",
    PROJECT_ROOT / "state",
)

PULL_DIR = PROJECT_ROOT / "output" / "self_hosted_monitor_state" / "pending_sql"
DEFAULT_DIRS = (PULL_DIR, PROJECT_ROOT / "output" / "data_quality_state" / "pending_sql")


def _apply(pulled_dir: Path, base: str, host: str, select=automatic, expected=None) -> int:
    token = keychain_token()

    async def run() -> dict:
        async with supabase_session(token) as client:
            return await apply_pulled(pulled_dir, client, base=base, host=host, select=select, expected=expected)
    report = asyncio.run(run())
    for path in report["applied"]:
        print(f"applied {path}")
    for path, guard in report["rejected"]:
        print(f"rejected {path} ({guard})")
    for path, reason in report.get("skipped", []):
        print(f"skipped {path} ({reason})")
    if report["stopped"]:
        print(f"stopped {report['stopped']}\n{report['error']}")
    print(f"summary: applied {len(report['applied'])}, rejected {len(report['rejected'])}, "
          f"stopped {int(bool(report['stopped']))}")
    return 1 if report["stopped"] else 0


def _auto_review(directories: list[Path], state_dirs: list[Path]):
    pending = [path for directory in directories if directory.is_dir()
               for path, _ in list_pending(directory) if is_discovery_sql(path)]
    return review_files(pending, state_dirs=state_dirs, peer_paths=peer_queue_files(directories))


def main() -> int:
    parser = argparse.ArgumentParser(description="列出待执行的 SQL 文件；--apply 经 Supabase MCP 执行；--mark-applied 登记已执行的文件；--install-schedule 安装每 5 分钟运行 --apply 的 launchd 定时任务")
    parser.add_argument("--dir", type=Path, action="append",
                        help="pending_sql directory (repeatable); the first one receives the files pulled from the "
                             "monitor host; default: the local monitor and data-quality state directories")
    parser.add_argument("--mark-applied", type=Path, metavar="FILE",
                        help="move an executed SQL file into applied/ (on the monitor host too when it was pulled from there)")
    parser.add_argument("--apply", action="store_true",
                        help="pull, then execute the pulled files through the Supabase MCP in filename order and mark "
                             "them applied; a file failing its own SQL checks moves to rejected/ and the run continues; "
                             "a read-only token or a non-SQL failure stops the run (exit code 1)")
    parser.add_argument("--apply-reviewed", nargs="+", metavar="FILE",
                        help="pull, then execute only these discovery batch files (by file name) after their plans "
                             "were reviewed; --apply leaves discovery batch files waiting for this review")
    parser.add_argument("--reject-reviewed", nargs="+", metavar="FILE",
                        help="move these discovery batch files to rejected/ after their plans failed review; "
                             "the batch plans the stage again (needs --reason)")
    parser.add_argument("--auto-review", action="store_true",
                        help="classify discovery batch SQL in the pending directories (auto_apply / human / "
                             "reject_and_replan) and print the result; does not execute or pull")
    parser.add_argument("--apply-auto", action="store_true",
                        help="classify, then execute only auto_apply discovery files through the same "
                             "transaction gates as --apply-reviewed; launchd --apply still skips discovery files")
    parser.add_argument("--state-dir", type=Path, action="append",
                        help="directory that contains scheduled_discovery/<batch>/ (repeatable); "
                             "used by --auto-review and --apply-auto to locate plan.json")
    parser.add_argument("--reason", help="why the reviewed plan is wrong, stored as the rejection error")
    parser.add_argument("--install-schedule", action="store_true",
                        help="install and load the launchd agent that runs --apply every 5 minutes")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--remote-base", default=BASE)
    args = parser.parse_args()
    directories = args.dir or list(DEFAULT_DIRS)
    pulled_dir = directories[0].resolve()
    state_dirs = [path.resolve() for path in (args.state_dir or DEFAULT_STATE_DIRS)]
    if args.auto_review or args.apply_auto:
        decisions = _auto_review(directories, state_dirs)
        print(format_decisions(decisions), end="")
        if not args.apply_auto:
            return 0
        # 只执行第一个目录（执行目录）里被放行的那几个路径，且内容必须与审阅时读到的相同（guarded_sql 核对）
        contents = auto_apply_contents(decisions, pulled_dir)
        if not contents:
            return 0
        return _apply(pulled_dir, args.remote_base, args.host, select=approved(contents), expected=contents)
    if args.install_schedule:
        path = install_plist(LAUNCHD_LABEL)
        load_agent(LAUNCHD_LABEL, path)
        print(f"loaded {path}")
        return 0
    if args.apply:
        return _apply(pulled_dir, args.remote_base, args.host)
    if args.apply_reviewed:
        unknown = [name for name in args.apply_reviewed if not is_discovery_sql(Path(name))]
        if unknown:
            raise SystemExit(f"not discovery batch SQL files: {unknown}")
        # 审阅的文件可能已被重新规划替换或已执行：指定的文件必须都还在待执行，否则什么也不执行
        pull_pending(pulled_dir, base=args.remote_base, host=args.host)
        waiting = {path.name for path, _ in list_pending(pulled_dir)}
        missing = [name for name in args.apply_reviewed if name not in waiting]
        if missing:
            raise SystemExit(f"reviewed files are not waiting: {missing}")
        return _apply(pulled_dir, args.remote_base, args.host, select=reviewed(args.apply_reviewed))
    if args.reject_reviewed:
        if not args.reason:
            raise SystemExit("--reject-reviewed needs --reason")
        pull_pending(pulled_dir, base=args.remote_base, host=args.host)
        for name in args.reject_reviewed:
            path = pulled_dir / name
            if not is_discovery_sql(path) or not path.is_file():
                raise SystemExit(f"not a waiting discovery batch SQL file: {name}")
            reject_pulled(path, f"review_rejected: {args.reason}", pulled_dir, base=args.remote_base, host=args.host)
            print(f"rejected {path}")
        return 0
    if args.mark_applied:
        path = args.mark_applied.resolve()
        if path.is_relative_to(pulled_dir):
            # 先移动服务器上的文件；失败即终止，本地文件保持待执行
            print(mark_applied_remote(str(path.relative_to(pulled_dir)), base=args.remote_base, host=args.host))
        print(mark_applied(path))
        return 0
    for path in pull_pending(directories[0], base=args.remote_base, host=args.host):
        print(f"pulled {path}")
    for directory in directories:
        entries = list_pending(directory) if directory.is_dir() else []
        print(f"{directory}: {len(entries)} pending")
        for path, header in entries:
            print(f"  {path}")
            for line in header:
                print(f"    {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
