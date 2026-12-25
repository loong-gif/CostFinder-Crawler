import argparse
import base64
import json
from datetime import datetime, timezone
from pathlib import Path

from utils.monitor_host import BASE, remote_python, remote_powershell


REMOTE = """
import json, sys, os, subprocess, time, fcntl
from collections import Counter
from utils.scheduled_discovery import ROOT, COMMAND, load, save, claims, MAX_PARALLEL_BATCHES
from utils.discovery_parallel import run_parallel
from utils.discovery_sql import ids_args
from utils.page_discovery_run import finished
from utils.crawl_schedule_state import load_state
from utils.discovery_batch import decisions_path, discovered_path

paths = [ROOT / name for name in names]
for p, receipt in zip(paths, receipts):
    assert load_state('registration',p)['pending'] == receipt, p
os.environ['TMPDIR'] = str(ROOT.parent/'tmp')
cmd = [sys.executable, str(COMMAND)]

def step(p):
    state = load(p)
    pages = p/'pages'
    for stage, action, after in [('discover','discover-pages','review'),('review','review-pages','render'),('render','render-pages','crawl')]:
        if state['stage'] != stage:
            continue
        args = [action,'--batch-dir',str(pages)]
        if stage == 'discover':
            ids = state['business_ids']
            assert ids
            args += ['--limit', str(len(ids)), *ids_args(ids)]
        result = subprocess.run(cmd+['run-task','--state-dir','state','--task','discovery_sites','--timeout-minutes','40','--',*cmd,*args],capture_output=True,text=True)
        if result.returncode:
            print(p.name, stage, result.returncode, result.stdout[-260:],flush=True)
            return result.returncode
        state['stage'] = after
        state.pop('failure',None)
        save(p,state)
    return 0

if execute:
    with (ROOT/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        todo = [p for p in paths if load(p)['stage'] in ('discover','review','render')]
        end = time.monotonic()+3600
        failed, left = run_parallel(todo,claims,step,MAX_PARALLEL_BATCHES,lambda: time.monotonic()<end)
        print('failed',failed,'left',len(left))
else:
    rows = []
    for p in paths:
        s = load(p)
        pages = p/'pages'
        d = discovered_path(pages)
        a = decisions_path(pages)
        bs = json.loads(d.read_text())['businesses'] if d.exists() else []
        decisions = json.loads(a.read_text())['decisions'] if a.exists() else []
        if reviewed:
            rows.extend([{k:r.get(k) for k in ('business_id','kind','url','title','ocr_required')}
                         for r in decisions if r['decision']!='skip'])
            continue
        rows.append(dict(batch=p.name,stage=s['stage'],ids=s['business_ids'],
            finished=[b['business_id'] for b in bs if finished(b)],
            failed=[[b['business_id'],q['url']] for b in bs for q in b['pages'] if q['status']=='scrape_failed'],
            pages=[[r['business_id'],r['kind'],r['url'],r['decision']] for r in decisions if r['decision']!='skip']))
    print(json.dumps(rows))
"""


def reviewed_pages(records, workbook, results, destination):
    from openpyxl import load_workbook

    sheet = load_workbook(workbook, read_only=True, data_only=True)["候选网页"]
    original = dict(enumerate(sheet.iter_rows(min_row=2, values_only=True), 2))
    reviews = json.loads(results.read_text())
    if len(reviews) != len(original) or {r["row"] for r in reviews} != set(original):
        raise ValueError("审核行号与原表不一致")
    kinds = {"优惠": "promotion", "会员": "membership", "价目表": "pricing"}
    source = {}
    for r in records:
        key = r["business_id"], r["url"], r["kind"]
        if key not in source or r["ocr_required"]:
            source[key] = r
    selected = []
    for r in reviews:
        _, label, city, name, url, bid, _ = original[r["row"]]
        if (label, city, name, url) != (r["type"], r["city"], r["name"], r["url"]):
            raise ValueError(f"审核行与原表不一致 {r['row']}")
        if r["verdict"] == "值得入库":
            page = source[bid, url, kinds[label]]
            selected.append(dict(page, city=city, business=name, decision="add", review_row=r["row"]))
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "decisions.json").write_text(json.dumps({"decisions": selected}, ensure_ascii=False))
    print(len(selected), "records", len({r["url"] for r in selected}), "urls")


REVIEW_RUN = """
import os, sys, subprocess, shlex, fcntl
from pathlib import Path
from utils.scheduled_discovery import COMMAND
from scripts.scheduled_discovery import site_capacity
from utils.state_db import transaction
import time

root = Path('state/reviewed_20261219')
lock = (root / '.lock').open('a')
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
while True:
    with transaction(Path('state')) as db:
        last = db.execute("select exit_code from runs where task=? order by id desc limit 1",
                          ('reviewed_pages',)).fetchone()
    if not last or last[0] is not None:
        break
    time.sleep(30)
os.environ['TMPDIR'] = str(Path('state/tmp').resolve())
cmd = [sys.executable, str(COMMAND)]
def process(decisions):
    raw = decisions.parent / 'raw'
    os.environ['COSTFINDER_RAW_DIR'] = str(raw.resolve())
    for action in [['crawl','--workers','2','--engine',engine], ['extract-pages','plan','--raw-dir',str(raw)]]:
        if not site_capacity():
            raise RuntimeError('host capacity')
        env = os.environ.copy()
        if action[0] == 'extract-pages':
            env.update(LLM_BACKEND='cpa', LLM_MODEL='gpt-6-luna')
        result = subprocess.run(cmd+['run-task','--state-dir','state','--task','reviewed_pages',
            '--timeout-minutes','90','--',*cmd,*action,'--decisions',str(decisions)], env=env)
        if result.returncode:
            return False
    return True

with transaction(Path('state')) as db:
    history = db.execute("select command, exit_code from runs where task=? order by id",
                         ('reviewed_pages',)).fetchall()
latest = {}
for command, code in history:
    args = shlex.split(command)
    if '--decisions' in args:
        latest[args[args.index('--decisions') + 1]] = (args[2], code)

failed = [path for path in paths if path in latest and latest[path][1] != 0]
for path in paths:
    if path in latest and (path in failed or latest[path] == ('extract-pages', 0)):
        continue
    if not process(Path(path)):
        failed.append(path)
retry_failed = False
for path in failed:
    if not process(Path(path)):
        retry_failed = True
sys.exit(int(retry_failed))
"""


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--reviewed", type=Path)
    mode.add_argument("--reviewed-start", type=int)
    mode.add_argument("--reviewed-rows", type=int, nargs="+", help="按原审核行号重新抓取并生成计划")
    parser.add_argument("--engine", choices=["firecrawl", "scrapling"], default="firecrawl")
    parser.add_argument("--resolved-url", help="单条重试时使用已确认的跳转地址，仅允许末尾斜杠差异")
    args = parser.parse_args()
    if args.resolved_url and len(args.reviewed_rows or []) != 1:
        parser.error("跳转地址仅适用于一条审核记录")
    if args.reviewed_start is not None or args.reviewed_rows:
        records = json.loads(Path("output/discovery_backlog_20261215/reviewed/decisions.json").read_text())["decisions"]
        directory = "state/reviewed_20261219"
        if args.reviewed_rows:
            selected_rows = set(args.reviewed_rows)
            records = [r for r in records if r["review_row"] in selected_rows]
            if sorted(r["review_row"] for r in records) != sorted(args.reviewed_rows):
                parser.error("审核行号缺失或重复")
            if args.resolved_url:
                if args.resolved_url.rstrip("/") != records[0]["url"].rstrip("/"):
                    parser.error("跳转地址与原审核网址不一致")
                records[0]["url"] = args.resolved_url
            directory += datetime.now(timezone.utc).strftime("/refresh_%Y%m%dT%H%M%SZ")
            print(directory, flush=True)
        urls = sorted({r["url"] for r in records})
        start = args.reviewed_start or 0
        if start not in [0, *range(6, len(urls), 12)]:
            parser.error("invalid reviewed range")
        batches = {}
        for offset in [0, *range(6, len(urls), 12)]:
            if offset < start:
                continue
            selected = set(urls[offset:offset + (12 if offset else 6)])
            batches[f"{directory}/{offset}/decisions.json"] = json.dumps(
                {"decisions": [r for r in records if r["url"] in selected]})
        source = f"batches={batches!r}\n" + """
from pathlib import Path
for name, payload in batches.items():
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text() != payload:
        raise ValueError('reviewed batch changed')
    if not path.exists():
        path.write_text(payload)
"""
        code = f"import os; os.chdir({BASE!r}); os.execl('.venv/bin/python','.venv/bin/python','-')"
        remote_python(code, stdin=source.encode(), timeout=120)
        runner = f"paths={list(batches)!r}\nengine={args.engine!r}\n" + REVIEW_RUN
        encoded = base64.b64encode(runner.encode()).decode()
        print(remote_powershell(f"""
$ErrorActionPreference = 'Stop'
$name = 'CostFinderReviewedPages20261219'
if ((Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue).State -eq 'Running') {{ throw 'reviewed pages already running' }}
$action = New-ScheduledTaskAction -Execute 'wsl.exe' -Argument '-d Ubuntu --cd {BASE} -- {BASE}/.venv/bin/python -c "import base64;exec(base64.b64decode(''{encoded}''))"'
$principal = New-ScheduledTaskPrincipal -UserId 'loong' -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
(Get-ScheduledTask -TaskName $name).State
"""))
        return
    rows = json.loads(Path("output/discovery_backlog_20261215/verified.json").read_text())
    receipts = [r["receipt"] for r in rows]
    names = [s.partition("_")[0] for s in receipts]
    assert len(set(names)) == len(rows) == 99
    source = f"names={names!r}\nreceipts={receipts!r}\nexecute={args.execute!r}\nreviewed={bool(args.reviewed)!r}\n" + REMOTE
    code = f"import os; os.chdir({BASE!r}); os.execl('.venv/bin/python','.venv/bin/python','-')"
    result = remote_python(code, stdin=source.encode(), timeout=18100)
    if args.execute:
        print(result)
    elif args.reviewed:
        base = Path("output/discovery_backlog_20261215")
        reviewed_pages(json.loads(result), base / "export_sheet/candidate_pages.xlsx",
                       args.reviewed, base / "reviewed")
    else:
        data = json.loads(result)
        assert [r["batch"] for r in data] == names
        Path("output/discovery_backlog_20261215/pages.json").write_text(result)
        from collections import Counter
        print(Counter(r["stage"] for r in data), len(set(i for r in data for i in r["finished"])))
