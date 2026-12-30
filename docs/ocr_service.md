# OCR 服务

图片里的促销与会员权益由服务器上的 PaddleOCR 识别（`utils/ocr_service.py`，PP-OCRv6 模型）。它运行在独立的
Python 3.12 环境 `/home/loong/ocr_service`（PaddlePaddle 3.x 没有 Python 3.14 的安装包；系统库 `libgomp` 解压在该目录的
`lib_root/`，不改系统；关闭 oneDNN 加速以避开 PaddlePaddle 3.x 的 `ConvertPirAttribute2RuntimeAttribute` 报错），
监听服务器 8082 端口（服务器的 Tailscale-In 规则放行 tailnet 内的全部端口），由 Windows 任务 `CostFinderOcrService`（部署时由 `ensure_ocr_task` 注册：登录时启动，之后每 5 分钟检查一次，进程不在就重新启动，不设运行时长上限，
`wsl.exe -d Ubuntu -- /home/loong/costfinder_monitor/run_ocr_service.sh`，运行记录为 `costfinder.db` 中任务 `ocr_service`）启动。
流水线的唯一入口是 `utils.paddle_ocr_markdown.ocr_lines`，直接调用 `utils.service_endpoints` 中的地址（本机经 Tailscale
地址 `http://100.66.84.101:8082`，监控主机上的任务 `http://127.0.0.1:8082`）。服务暂时不可用时 `ocr_lines` 按递增间隔重试，
仍失败即终止命令。服务逐张识别；抓取与可见性核验经 `cached_ocr_lines` 调用，识别结果按图片内容存入
`state/visibility_ocr_images/`（保留 30 天），同一张图片只识别一次。更换识别模型时删除该目录里的 `.json` 文件。
同一行的多个检测框按纵向位置合并为一行（`utils/ocr_rows.py`），服务名与价格因此保持在同一行。
`tests/test_image_ocr.py` 里三个依赖真实识别的测试在服务不可达时跳过。
