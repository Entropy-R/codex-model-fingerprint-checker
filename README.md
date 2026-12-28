# Codex 对话诊断

在项目目录运行 `python .\check_astra.py`，按序号选择本机对话。
抽检提示处直接回车，仅只读分析本地日志。输入 `y` 会额外运行一批
Dubias 指纹检测。终端显示一条综合判断，运行结束即退出。

## 环境

Windows、Python 3.8+、本机 Codex 的 state_*.sqlite 和会话日志。
默认使用 CODEX_HOME 或 ~/.codex。日志分析只依赖 Python 标准库。

抽检需要 Node.js 22+ 和已登录的原生 codex.exe。首次部署依赖时运行
`npm ci --ignore-scripts`。使用 [Dubias](https://github.com/Ikaleio/dubias)
随包提供的指纹库，包含 gpt-6.3-astra。

## 检测范围

按所选对话最新轮记录的模型和推理档位发起 3 个独立的 Codex CLI 任务，
禁用 Dubias 补测。默认每组等待 240 秒，覆盖 CLI 启动、生成和退出，
可用 `--timeout 300` 调整。JSON 中的 samples 记录各组耗时、数字数量和失败类型。
依次查找 PATH 中的 codex.exe、桌面版版本子目录中最近修改的 codex.exe、
npm 安装包内的原生程序。当前 CLI 的登录和服务商配置可能与历史对话不同。
检查会消耗额度，CLI 可能保留独立任务记录。原对话继续运行。
独立结果只反映新请求，无法追溯原回答的后台模型或衡量解题能力。

综合判断关注最近两轮的模型和档位变化、本轮用量模型、上下文和压缩记录。
上下文占用按最近一次用量快照估算，达到 90% 提醒。
仅在三组有效且 Dubias 提供校准概率时记录置信度，首选达到 95% 才提示匹配或偏移。
这两个阈值是工具提示规则。任务难度和工具等待会影响推理量和速度。

## 本地记录

每次分析写入 history/runs/ 下的独立 JSON，并追加 history/history.jsonl。
报告含会话 ID、逐轮指标、压缩次数和可选的候选排名，速度按整轮耗时计算。
进行中轮次只统计已写入的完整日志。旧版报告保留原格式。
抽检失败仍保存本地分析，退出码为 1。

旧版 llm_checker.py 和 data/unified_bank.json 来自
[llm-checker](https://github.com/rcell233/llm-checker)，许可见 THIRD_PARTY_LICENSE-MIT.txt。
当前入口使用 Dubias。
