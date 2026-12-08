# waveform_sweep_viewer（瞬态仿真波形浏览器）

## 概况与交付

Cadence SystemSI 瞬态仿真波形浏览器，可拖动批量扫描的参数滑块观察波形变化。本地桌面浏览器将扫参 CSV 中的参数组合与各工况（case）的 CUR 电压波形关联，用于切换工况、查看共同稳态区间、复制统计和离线分享；不运行仿真，也不修改原始数据。当前为 v2.0.0，使用 Python 3.14、PySide6、pyqtgraph 和 NumPy。交付整个 Windows 目录包 `dist/<PACKAGE_NAME>/`（同名 EXE 和 `_internal/`），不交付相邻数据或整个 `dist/`；版本及包名以 `app_info.py` 为准。

## 规则与限制

- 输入按 CSV 和文本电压 CUR 的结构判定，不按导出软件名或扩展名保证兼容。时间（秒）非递减，电压（伏）和时间均须有限；整批波形驻留内存。case 只接受无盘符、不含 `..` 的相对路径；重定位须唯一，不视为对所有路径逃逸的防护。
- 设置格式 1、2 按 CSV 原始字节的 SHA-256 校验。仅在当前设置文件缺失时读 `<CSV主文件名>_data/settings.json`，不迁移；忽略旧 GPU、线程、稳态分窗与判据字段。快照另核对结果根目录、有序文件名及重定位选项；兼容旧单文件清单，不读旧缓存目录。读取不全可查看，不可保存快照。
- 单曲线连续尾段至少要有 24 个不同采样时刻，每条可见曲线在共同区间至少要有 8 个；无法判定时自动模式暂停，可切回手动。未采到的峰值无法恢复，稳态起点不是收敛证明。
- 目标为 64 位 Windows 10/11；依据限于 Windows 11、合成波形和离屏界面，不外推到 Windows 10、原生桌面交互或真实业务数据。取消操作不能保证中断阻塞的网络 I/O。
- 源码改动后用 `build.bat` 重打包，纯文档或记忆改动不打包；已有 `.venv` 会被复用，不自动校正 Python 版本。Linux 构建须用 Wine 和 Windows Python 3.14 运行同一入口。运行图标只带 ICO；说明、截图、测试输出不入 `dist/`。沿用根目录保留 `LICENSE`、不额外复制入包并保留依赖许可的约定，不据此推断一般许可义务。

## 设计与决策

- **选工况 → 读波形**：先导入参数索引，不自动启动耗时 I/O；联动滑块只选实际存在、其他参数变化最少的工况。手动加载时默认并行读 CUR；选用缓存且设置匹配时先读快照，失败再读 CUR。按用户要求只用 CPU 绘图，读取线程数自动确定。
- **保存与刷新分开**：为避免无意写盘，设置和内存波形分别手动、原子写入 CSV 旁的 `<CSV文件名>.settings.json` 和 `<CSV文件名>.waveforms.npz`。重置、退出不保存设置；重新加载读原始数据，不覆盖快照。稳态结果不持久化。
- **确定选区 → 绘图与统计**：两个窗口尺度同时检查典型电平和原始峰值包络，取可见曲线稳定区间的交集，再受手动终点限制。为兼容偏置振荡或直流平台且避免反复调参，不强制跨零或对称，只暴露最大允许误差（默认 50%）；旧数据重算的起点可能改变。
- **显示不改变测量口径**：起止值随横轴单位换算，内部按秒裁剪；均值与 RMS 按选区样点而非时间加权，视图缩放不改统计。界面启动最大化，绘图区 16:9，分隔布局可保存，版本仅在标题显示。

## 资料地图

相对仓库根；同一行并列同级路径，本地和生成目录不展开。

```text
.
├── AGENTS.md                     唯一项目记忆
├── README.md、LICENSE            公开使用说明、CC BY-NC-SA 4.0 正式条款
├── app_info.py、requirements.txt 应用与包标识、固定依赖
├── main.py、gui_settings.py      主窗口与操作入口、设置校验
├── sweep_data.py                 CSV/CUR 解析、参数联动与样点统计
├── sweep_cache.py、stability.py  批量读取与快照、稳态与共同区间
├── gui_smoke.py                  合成数据界面检查（main.py --smoke-check）
├── build.bat、SweepWaveViewer.spec  Windows 构建入口、PyInstaller 配置
├── assets/
│   ├── systemsi-sweep.ico        运行图标
│   └── systemsi-sweep.png、systemsi-sweep.svg  图标素材
├── docs/
│   └── interface.png             README 客户区截图；Windows 离屏重拍可设 QT_QPA_PLATFORM=minimal:enable_fonts，从成图核对中文
├── .git/、.gitattributes、.gitignore  仓库元数据、文本与忽略规则（不保护已跟踪文件）
├── .venv/、build/、dist/          本地依赖、构建中间产物、版本目录及并列的本地数据
└── tests/、tmp/                  本地测试与临时工作区
```
