# ErpConnector

外部 ERP 连接器：独立进程，由主程序启动，stdin/stdout 一行一个 JSON，协议要点见 `scripts/erp_yingtao/yingtao_connector.py` 开头的说明。

## 下载（0.4.3）

一个平台只下载一个 zip，解压得到 `yingtao-connector` 文件夹，整个文件夹放到固定位置，在主程序里选其中的可执行文件。

| 平台 | 下载 | 在主程序里选的文件 |
|---|---|---|
| macOS 10.15+（Intel 与 Apple 芯片） | [yingtao-connector-macos-0.4.3.zip](tools/erp-connectors/yingtao/yingtao-connector-macos-0.4.3.zip?raw=true) | `yingtao-connector` |
| Windows 7+ x64 | [yingtao-connector-windows-0.4.3.zip](tools/erp-connectors/yingtao/yingtao-connector-windows-0.4.3.zip?raw=true) | `yingtao-connector.exe` |

macOS 版没有用开发者证书签名，经浏览器下载后会被系统拦截，解压后先执行 `xattr -dr com.apple.quarantine <yingtao-connector 文件夹>`。

## 目录

| 目录 | 内容 |
|---|---|
| `scripts/erp_yingtao/` | 樱桃云连接器源码（Python）、单测、打包脚本 |
| `tools/erp-connectors/yingtao/` | 打包产物；macOS 版在 `macos/yingtao-connector/`（选 `yingtao-connector`），Windows 版在 `windows/yingtao-connector/`（选 `yingtao-connector.exe`）；上面两个 zip 是这两个目录的压缩包 |

- 单测：`python3 scripts/erp_yingtao/test_yingtao_connector.py`
- 打包 macOS：`bash scripts/erp_yingtao/build_connector.sh`（产物写回 `tools/erp-connectors/yingtao/macos/`）；Windows 用 `build_connector.bat`
- 打 zip：两个平台的目录都更新后运行 `bash scripts/erp_yingtao/pack_zips.sh`
