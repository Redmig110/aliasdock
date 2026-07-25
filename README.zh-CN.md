# IC-VeilMail

<p align="center">
  <strong>本地优先的 iCloud 隐藏邮箱、收件台、验证码与发件控制台。</strong>
</p>

<p align="center">
  <a href="./README.md">English</a> | <a href="./README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white">
  <img alt="本地 Web 界面" src="https://img.shields.io/badge/UI-Local%20Web-2E7D6B">
  <img alt="MIT 许可证" src="https://img.shields.io/badge/License-MIT-222222">
</p>

IC-VeilMail 将原有隐藏邮箱命令行流程扩展为完整的浏览器本地控制台。界面直接由 Python 提供服务，不需要 Node.js 前端构建工具，也不需要 EXE。

## 功能

- 按标签生成并保留 iCloud 隐藏邮箱。
- 同步现有别名，可选择修改 iCloud 云端标签或仅修改本地标签。
- 将地址标记为可用、已用或废弃，并在确认后永久删除符合条件的云端别名。
- 通过 IMAP 接收转发邮件，使用 IMAP IDLE 实时更新，并在本地提取验证码。
- 搜索、查看、多选、移到废纸篓或永久删除邮箱邮件。
- 通过单独配置的 SMTP 账户发送纯文本或 HTML 富文本邮件，支持抄送、密送、附件及 CID 正文图片。
- 导出地址和邮件 CSV。
- 支持全球 iCloud 与中国大陆 iCloud 区域。
- 凭据和邮件数据仅保存在本机。

## 快速开始

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/Redmig110/ic-veilmail.git
cd ic-veilmail
uv sync --python 3.12
uv run ic-veilmail
```

打开 [http://127.0.0.1:8665](http://127.0.0.1:8665)。服务默认只监听本机回环地址。

Windows 用户也可以双击 `start-ic-veilmail.bat`。

需要独立数据目录时：

```bash
uv run ic-veilmail --data-dir ./data --region global
```

为兼容原项目，仍保留 `uv run hidemyemail-web` 和 `uv run hidemyemail` 命令。

## iCloud 访问

生成、同步或修改隐藏邮箱需要已登录的 iCloud 网页 Cookie。可在 **设置** 中粘贴 Cookie 或 cURL 请求，也可以安装可选的浏览器捕获依赖：

```bash
uv sync --python 3.12 --extra capture
```

Cookie 捕获使用独立浏览器配置，不读取日常浏览器配置。

## 收件与发件

在 **设置** 中配置 IMAP 后即可接收转发邮件。iCloud Mail 推荐配置：

- IMAP 主机：`imap.mail.me.com`
- 端口：`993`
- SSL：开启
- 账户：完整 iCloud 邮箱地址
- 密码：Apple App 专用密码

SMTP 发件需单独配置：

- SMTP 主机：`smtp.mail.me.com`
- 端口：`587`
- 安全连接：`STARTTLS`
- 账户：完整 iCloud 邮箱地址
- 密码：Apple App 专用密码

隐藏邮件地址是转发别名，不是 SMTP 登录账户。发件时使用 SMTP 设置中的真实邮箱账户。

QQ 邮箱等其他服务商只要提供 STARTTLS 或隐式 TLS 的 SMTP 服务也可以使用。请填写对应服务商的 SMTP 主机、端口、完整账户名及应用密码或授权码；实际发送限制仍由服务商决定。

富文本编辑器支持格式化文字与 GIF、JPEG、PNG、WebP 正文图片混排，可通过工具栏选择、剪贴板粘贴或拖放插图。正文图片使用兼容邮件客户端的 CID MIME 部件，而不是 Data URL。

IC-VeilMail 的普通附件和正文图片合计最多 10 个，单文件及原始文件合计上限均为 14 MiB，为 MIME 编码后的 iCloud Mail 20 MB 邮件上限预留空间；普通 SMTP 发信无法使用 Mail Drop。

## 本地数据

以下运行文件已明确排除，不会上传到 GitHub：

- `cookies.txt` 及 Cookie 备份
- `.cookie-browser-profile/` 与浏览器登录态
- `inbox_config.json` 与 `smtp_config.json`
- `hidemyemail.db` 及 SQLite 辅助文件
- `emails.txt`、`exports/`、日志、缓存和 `.omx/`

Windows 上保存的 IMAP/SMTP 密码使用 DPAPI 按当前用户加密。

## 开发与验证

```powershell
uv sync --python 3.12 --group dev
$env:PYTHONPATH = "src"
uv run pytest -q
uv run ruff check src tests
uv build
```

## 安全说明

- 控制台应保持绑定在 `127.0.0.1`，它没有用于公网部署的登录层。
- 不要提交 Cookie、邮箱凭据、数据库、导出文件或浏览器配置。
- iCloud 网页接口可能独立变化。
- 凭据如有泄露，应立即在对应服务商处撤销。

## 来源与许可证

IC-VeilMail 基于 [rtunazzz/hidemyemail-generator](https://github.com/rtunazzz/hidemyemail-generator) 开发，保留原 Git 历史与 MIT 许可证。详见 [LICENSE](./LICENSE)。
