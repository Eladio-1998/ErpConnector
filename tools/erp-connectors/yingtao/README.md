# 樱桃云外部 ERP 连接器（打包产物）

主程序通过「设置 → ERP 账号绑定 → 添加外部连接器」使用，客户用自己的樱桃云账号登录。暂不随主程序安装包发布，需要时把对应平台的 zip 发给客户，解压得到 `yingtao-connector/` 目录，整个目录放到固定位置后在主程序里选其中的可执行文件。

| 下载 | 解压后同下列目录 | 平台 | 在主程序里选的文件 |
|---|---|---|---|
| `yingtao-connector-macos-<版本>.zip` | `macos/yingtao-connector/` | macOS 10.15+，Intel 与 Apple 芯片（universal2），ad-hoc 签名 | `yingtao-connector` |
| `yingtao-connector-windows-<版本>.zip` | `windows/yingtao-connector/` | Windows 7+ x64（Python 3.8 + PyInstaller 5.13.2 打包，未签名） | `yingtao-connector.exe` |

- 源码与单测：`scripts/erp_yingtao/`（`yingtao_connector.py` 协议层、`yingtao_client.py` 樱桃云接口）。
- 重新打包：macOS 运行 `scripts/erp_yingtao/build_connector.sh [pyinstaller 路径]`；Windows 运行 `scripts\erp_yingtao\build_connector.bat`（Python 3.8 x64 + `pyinstaller==5.13.2`，Win7 不支持更高版本的 Python）。两个平台的目录都更新后，在 macOS 上运行 `scripts/erp_yingtao/pack_zips.sh` 重新生成两个 zip（文件名带版本号，旧版本的 zip 会删掉）。
- 为什么是目录而不是单个文件：PyInstaller 单文件形式每次启动都要先把运行环境解压到临时目录，macOS 实测每次启动到握手返回要 12.6～16 秒（目录形式 0.05 秒），被强制结束时解压出的临时目录会留下；Windows 上未签名的单文件程序也更容易被杀毒软件误报。所以保持目录形式，分发时用 zip。
- 协议要点：`scripts/erp_yingtao/yingtao_connector.py` 开头的说明。
- 连接器的登录信息保存在 macOS `~/.yingtao-connector/`、Windows `%APPDATA%\yingtao-connector\`。
- 给客户的 macOS 版本若通过浏览器、微信等下载，系统会加隔离标记而拦截运行，解压后先执行 `xattr -dr com.apple.quarantine <解压出的 yingtao-connector 目录>`；正式分发前需要用公司证书签名并公证。
