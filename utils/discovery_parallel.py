from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Callable


def run_parallel(batches: list[Path], claims_of: Callable[[Path], frozenset[str]], run_one: Callable[[Path], int],
                 max_parallel: int, can_start: Callable[[], bool]) -> tuple[list[str], list[str]]:
    """按顺序推进批次，最多 max_parallel 个同时进行；与进行中的批次改动对象有交集的批次等它们结束再开始。
    can_start 为假时不再开始新的批次。返回 (失败的批次, 没有开始的批次)。"""
    queue, failed, running = list(batches), [], {}
    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        while queue or running:
            held = frozenset().union(*(claimed for _, claimed in running.values()))
            for batch in list(queue):
                if len(running) >= max_parallel or not can_start():
                    break
                claimed = claims_of(batch)
                if claimed & held:
                    continue
                queue.remove(batch)
                running[pool.submit(run_one, batch)] = (batch, claimed)
                held |= claimed
            if not running:
                break
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                batch, _ = running.pop(future)
                if future.result():
                    failed.append(batch.name)
    return failed, [batch.name for batch in queue]
