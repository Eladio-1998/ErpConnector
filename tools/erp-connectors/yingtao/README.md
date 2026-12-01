# 樱桃云外部 ERP 连接器（打包产物）

主程序通过「设置 → ERP 账号绑定 → 添加外部连接器」使用，客户用自己的樱桃云账号登录。暂不随主程序安装包发布，需要时把对应目录整个拷给客户。

| 目录 | 平台 | 在主程序里选的文件 |
|---|---|---|
| `macos/yingtao-connector/` | macOS 10.15+，Intel 与 Apple 芯片（universal2），ad-hoc 签名 | `yingtao-connector` |
| `windows/yingtao-connector/` | Windows 7+ x64（Python 3.8 + PyInstaller 5.13.2 打包，未签名） | `yingtao-connector.exe` |

- 源码与单测：`scripts/erp_yingtao/`（`yingtao_connector.py` 协议层、`yingtao_client.py` 樱桃云接口）。
- 重新打包：macOS 运行 `scripts/erp_yingtao/build_connector.sh [pyinstaller 路径]`；Windows 运行 `scripts\erp_yingtao\build_connector.bat`（Python 3.8 x64 + `pyinstaller==5.13.2`，Win7 不支持更高版本的 Python）。
- 协议要点：`scripts/erp_yingtao/yingtao_connector.py` 开头的说明。
- 连接器的登录信息保存在 macOS `~/.yingtao-connector/`、Windows `%APPDATA%\yingtao-connector\`。
- 给客户的 macOS 版本若通过浏览器、微信等下载，系统会加隔离标记而拦截运行；正式分发前需要用公司证书签名并公证。
