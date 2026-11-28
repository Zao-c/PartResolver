# PartResolver 本地启停与恢复手册

适用环境为 Windows PowerShell、Python 3.9.13 和本机 SQLite。命令执行完即退出，演示无需常驻服务。

## 启动与自检

~~~powershell
Set-Location 'D:/work/Tetra Pak Project'
$env:PYTHONIOENCODING = 'utf-8'
$runner = 'experiments/maintenance_agent/run.py'
python -B $runner doctor --strict
$LASTEXITCODE
~~~

本轮实测 19 项，14 PASS、0 FAIL、5 UNVERIFIED。未验证项涉及系统环境里的 LangGraph、PostgreSQL 驱动和服务、psql、支架授权。演示运行使用应用本地依赖。逐项细节以当前自检 JSON 为准。

## 停止和重试

正常停止可等待命令结束。演练中人工中断可用 Ctrl+C。重新启动后，先从原库追踪原维修单和需求单。若审批已完成且投递还在待处理，可用同一需求单 ID 重试 submit。若模拟接收端已有工单、只缺回执，先 reconcile 查看，再用 reconcile --recover 补齐原工单回执。真正要补证时，再对同一线程发送新的 request。

## 常见故障

| 发现 | 处理 |
|---|---|
| Python 入口找不到模块 | 在项目根目录运行上面的启动命令，核对 Python 环境与 [环境记录](ENVIRONMENT.md)。 |
| 数据库被锁定 | 等同一演练库的写进程结束，再查原单。W3 主库及其边文件应交由数据维护人检查。 |
| 维修单停在 NEEDS_EVIDENCE | 用 trace-request 查看原因码和实际工具。位号歧义时，补本轮明确位号。 |
| 没有看到回执 | 查 reconcile 的工单和回执计数。确认已有孤儿工单后，用授权演示工程师执行恢复。 |
| 需要回放审批或证据 | 用 trace-request 提供 case ID。草稿行的 occurrence 应出现在核验清单，摘要应一致；送达审计应能回查工单和回执 ID。 |
| 冻结校验异常 | 用下文只读校验流程核对指纹。保留历史文件与诊断输出。 |

## 恢复演练

使用新的演练目录。逐行在上面已设置 runner 的 PowerShell 窗口执行。

~~~powershell
$tag = [guid]::NewGuid().ToString('N')
$drill = New-Item -ItemType Directory -Path (Join-Path (Get-Location) "output/partresolver-$tag")
$db = Join-Path $drill.FullName 'repair.sqlite'
$common = @('--store',$db,'--thread','DRILL-F01','--principal','eng:demo','--confirmed-by','eng:demo','--quantity','1')
$first = python -B $runner request @common --text '标牌 359241-0228 损坏' --version issue-B | ConvertFrom-Json
if ($first.status -ne 'NEEDS_EVIDENCE' -or 'part_exists_at_multiple_positions' -notin $first.reasons) {
  throw 'F01 did not stop for a missing position'
}
python -B $runner trace-request --store $db --case-id $first.case_id

$draft = python -B $runner request @common --position A022.1 --operation-id "drill-$tag" | ConvertFrom-Json
if ($draft.case_id -ne $first.case_id -or $draft.revision -ne 2 -or $draft.status -ne 'REQUEST_DRAFTED') {
  throw 'F01 did not resume the same case'
}
$rid = $draft.request.request_id
python -B $runner approve --store $db --request-id $rid
python -B $runner submit --store $db --request-id $rid --simulate-lost-reply
python -B $runner reconcile --store $db
python -B $runner reconcile --store $db --recover
python -B $runner trace-request --store $db --case-id $draft.case_id --request-id $rid
~~~

预期第一次对账显示工单 1、回执 0。补回执后，工单仍为 1，回执与复核任务各 1，对账一致。最后一次追踪应保留 F01 两次观察以及原工单的恢复审计。演练数据库保存在上面创建的 output 子目录。

## 冻结资产校验

把 EVAL-005 校验工具的输出重定向到本次独立目录。历史报告和资料主库仅供读取。

~~~powershell
$tag = [guid]::NewGuid().ToString('N')
$checkDir = New-Item -ItemType Directory -Path (Join-Path (Get-Location) "output/freeze-$tag")
python -B -c 'import runpy,sys; from pathlib import Path; check=runpy.run_path("experiments/eval_005/verify_freeze.py")["main"]; check.__globals__["ART"]=Path(sys.argv[1]); raise SystemExit(check())' $checkDir.FullName
python -B experiments/eval_005/f_service_patch/verify_anchors.py
Get-FileHash -Algorithm SHA256 'experiments/w3_document_versioning/data/w3_versions.sqlite'
~~~

期望 ALL_OK True、anchors_ok True，W3 SHA-256 前缀 bb22ce69。应用从只读 W3 获取证据，业务写入应指向本次演练的新数据库。
