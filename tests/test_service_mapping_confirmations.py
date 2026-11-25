from __future__ import annotations

import json
import subprocess
import sys

from utils.pipeline_run import PROJECT_ROOT

# 每个进程写入 20 条各自的确认记录；没有锁时后写入的进程覆盖先写入进程新增的记录
WRITER = """
import sys
from pathlib import Path
from utils import service_mapping_confirmations as confirmations
confirmations.CONFIRMATIONS_PATH = Path(sys.argv[1])
for index in range(20):
    confirmations.record_confirmations([{"offer_raw_text": f"{sys.argv[2]} offer {index}", "item_name": "Botox",
                                         "service_name": "Botox"}])
"""


def test_batches_recording_confirmations_at_the_same_time_keep_each_others_records(tmp_path):
    path = tmp_path / "service_mapping_confirmations.json"
    path.write_text(json.dumps({"confirmations": []}))
    writers = [subprocess.Popen([sys.executable, "-c", WRITER, str(path), name], cwd=PROJECT_ROOT)
               for name in ("batch-a", "batch-b", "batch-c")]
    assert [writer.wait(timeout=120) for writer in writers] == [0, 0, 0]
    texts = {row["offer_raw_text"] for row in json.loads(path.read_text())["confirmations"]}
    assert len(texts) == 60
