# piui-dash

Raspberry Pi 3B + ILI9486 480×320 SPI 屏的个人仪表盘：实时显示 PC 的 CPU / 内存 / 磁盘 / 网速、时钟，以及一只跟着任务状态动的小鲸鱼。

![screenshot](screenshot.png)

## 架构

```
PC: statusd.py ──ssh stdin──> Pi: state_recv.py ──> /tmp/taskstatus.json
                                                        │
                                          Pi: pi_status2.py ──> /dev/fb0
```

- **statusd.py**（PC 端）：采集本机 CPU / 内存 / 磁盘 / 网速，并监视会话日志里的任务状态，每 2 秒打包成一行 JSON，通过一条常驻 SSH 管道推给 Pi；断线自动重连。
- **state_recv.py**（Pi 端）：从 stdin 读 JSON 行，原子替换状态文件。临时文件名带 pid，重连残留实例与新实例并发时互不覆盖。
- **pi_status2.py**（Pi 端）：20 Hz 主循环，把 RGB565 像素直接写进 framebuffer，不依赖 GUI 框架。

## 硬件与前提

- Raspberry Pi 3B（其它型号同样可用）
- ILI9486 480×320 SPI 屏，fbtft 驱动，`/dev/fb0` 可用（本项目用 `dtoverlay=waveshare35a`，SPI 20 MHz）
- Python 3.7+

## 部署

```bash
# Pi 端
sudo mkdir -p /opt/piui
sudo cp pi_status2.py state_recv.py pet.bin fontatlas.dat /opt/piui/
sudo cp pi-status.service /etc/systemd/system/
sudo systemctl enable --now pi-status

# PC 端（需要 psutil、zstandard）
pip install -r requirements.txt
set PI_HOST=pi@192.168.1.50       # PowerShell: $env:PI_HOST="pi@192.168.1.50"
pythonw statusd.py
```

Pi 端只需要标准库；`requirements.txt` 里的两个包仅 PC 端使用。

## 配置（环境变量）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `PI_HOST` | `pi@raspberrypi.local` | PC → Pi 的 ssh 目标，需已配置免密登录 |
| `PIUI_BASE` | `/opt/piui` | 字体/宠物资源与 `state_recv.py` 所在目录 |
| `PI_STATUS_JSON` | `/tmp/taskstatus.json` | 状态文件路径（Pi 端读写双方需一致） |
| `TRAE_LOGS` | `%APPDATA%/Trae CN/logs` | 会话状态来源日志目录 |
| `DSH_SESS` | `~/.dsh/sessions` | 会话状态来源目录 |
| `PI_SAVER` | `clock` | 屏保样式：`clock` / `breath` / `whale` |
| `PI_IDLE_SEC` | `600` | 无活动多少秒后进入屏保 |

`TRAE_LOGS` / `DSH_SESS` 按你自己的工具路径改即可；解析不到时仪表盘显示 `TRAE OFF`。

## 实现要点

**分层缓存。** 右侧数据区、宠物区、任务栏各自缓存成像素图层，内容不变时整块贴回，只有真正变化的区域重绘。数据/秒数两级刷新：秒数变化只重画顶部 46 行，数据变化才整屏。

**帧率与带宽。** 整屏 300 KB，SPI 20 MHz 链路约 2.5 MB/s，所以整屏刷新物理上限约 8 fps——瓶颈在总线不在 CPU。宠物动画改为只推贴图所在 150 行（144 KB），5 帧/秒常驻约 0.7 MB/s。

**局部写不会更快。** framebuffer stride 960 B、页大小 4096 B，fbtft 按脏页整行推送；逐行写 150 行会脏约 150 页（≈600 KB），比连续 234 行（≈55 页）更慢。

**实测（Pi 3B @900 MHz）**：整屏绘制 6.9 ms，常驻 CPU 3.9%（单核），RSS 16 MB。

## 测试

```bash
python tests/test_properties.py     # 零依赖属性测试，15 项
python3 tests/prop_state_recv.py    # 仅在 Linux 上跑：并发原子写验证
```

`test_properties.py` 不自带 pytest / hypothesis，内置极简生成器与反例记录，固定随机种子可复现。覆盖：文字缓存 LRU 上限、横向裁剪像素级正确性、mtime 缓存与陈旧数据、任务栏重绘签名、zstd 解析节流、会话清理、非有限浮点清洗、面积图/圆环/blit 越界等。

## 素材与许可

代码以 MIT 协议发布，见 [LICENSE](LICENSE)。

`pet.bin`（鲸鱼动画帧）与 `fontatlas.dat`（位图字体图集）为项目自带素材；若你要二次分发，请确认自己拥有这两份素材的使用授权，或用你自己的素材替换。
