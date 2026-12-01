# ErpConnector

外部 ERP 连接器：独立进程，由主程序启动，stdin/stdout 一行一个 JSON，协议要点见 `scripts/erp_yingtao/yingtao_connector.py` 开头的说明。

| 目录 | 内容 |
|---|---|
| `scripts/erp_yingtao/` | 樱桃云连接器源码（Python）、单测、打包脚本 |
| `tools/erp-connectors/yingtao/` | 打包产物；macOS 版在 `macos/yingtao-connector/`（选 `yingtao-connector`），Windows 版在 `windows/yingtao-connector/`（选 `yingtao-connector.exe`） |

- 单测：`python3 scripts/erp_yingtao/test_yingtao_connector.py`
- 打包 macOS：`bash scripts/erp_yingtao/build_connector.sh`（产物写回 `tools/erp-connectors/yingtao/macos/`）；Windows 用 `build_connector.bat`
