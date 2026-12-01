# 从干净检出启动本地演示

本流程适用于 Windows x64 和 Python 3.9。需要本地 Git、两版已授权工程资料及项目保留的离线 wheel 集。业务记录写入新建的演示库，工单投递使用模拟接收方。

## 1. 准备检出与依赖

在 PartResolver 项目根目录执行。若 Python 安装在其他路径，改用相应解释器。

```powershell
$basePython = 'D:/anaconda/python.exe'
$wheelBase = '.artifacts/pr-mainline-candidate'
$dest = Join-Path $PWD ('.artifacts/pr-stage5-clean/demo-' + [guid]::NewGuid().ToString('N').Substring(0,8))
& $basePython -I -B experiments/maintenance_agent/demo/prepare_clean.py `
  --destination $dest --python $basePython `
  --wheels "$wheelBase/r5-install/wheels" --wheel-manifest "$wheelBase/WHEELSET.txt"
```

脚本使用当前 `HEAD` 的 Git 归档，新建不继承系统包的 `.venv`。逐项核对 wheel 的大小与 SHA-256，离线安装验收版本并运行 `pip check`。本机 wheel 集有 50 个文件，含 `packaging` 的两个版本，安装选择已验收的 25.0，共 49 个包。

单独复制源登记表许可本地读取的两版 PDF、W3 和 D003 库、W5 和 W6 两份评测文件。源文件与复制件比对哈希，清单记录在新检出的 `preparation.json`。这些文件的使用范围是本地演示。

## 2. 跑 CLI 与业务回归

```powershell
Push-Location $dest
& '.venv/Scripts/python.exe' -I -B experiments/maintenance_agent/run.py doctor --strict
& '.venv/Scripts/python.exe' -I -B -X utf8 experiments/maintenance_agent/demo/five_minutes.py
Push-Location experiments/maintenance_agent
& ../../.venv/Scripts/python.exe -E -B -m evaluation.stage4_business
Pop-Location
```

五分钟演示依次核对环境、两条证据锚点、P01 模拟提报、F01 缺位号阻断、补证恢复和审计回放。阶段 4 评测通过本机 HTTP 复跑 30 项对账。

## 3. 启动工作台

保持在干净检出根目录，启动服务。

```powershell
$store = Join-Path $dest ('walkthrough-' + [guid]::NewGuid().ToString('N') + '.sqlite')
& '.venv/Scripts/python.exe' -I -B experiments/maintenance_agent/workbench/server.py --store $store --port 8765
```

浏览器打开 `http://127.0.0.1:8765/`，以工程师身份查「进料机构更换垫圈 495765-0000 位号 100」，选中候选。先看 BOM 页，再切图纸并点「预览引线」。生成待审核单，直接提报应被拦截，审批后提报，再点「对账」。然后查「标牌 359241-0228 损坏，请确认备件」，补选 `A022.1`，在同一维修单恢复。点击「已交付工单」里的 P01 工单回放。

已有 Playwright CLI 时，可在原项目根目录用下面的路径自动复跑浏览器。使用新的工作台业务库。

```powershell
New-Item -ItemType Directory -Force output/playwright | Out-Null
playwright-cli -s=partresolver-clean open http://127.0.0.1:8765/ --browser chrome
playwright-cli -s=partresolver-clean run-code --filename experiments/maintenance_agent/demo/workbench_walkthrough.js
playwright-cli -s=partresolver-clean close
```
