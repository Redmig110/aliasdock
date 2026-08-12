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

- 按标签常规保留隐藏邮箱，或通过唯一收件路由批量建立邮件型隐藏地址。
- 同步现有别名，可选择修改 iCloud 云端标签或仅修改本地标签。
- 将地址标记为可用、已用或废弃，并在确认后永久删除符合条件的云端别名。
- 通过 IMAP 自动同步收件箱、已发送与垃圾邮件，使用 IMAP IDLE 触发更新，并在本地提取验证码。
- 搜索、查看、多选、移到废纸篓或永久删除邮箱邮件。
- 复用已保存的 iCloud 网页登录态，以匹配的隐藏邮件地址发送带普通附件的新邮件或回复。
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

保存后的 Cookie 会自动复用，不需要每次发信都重新登录。只有 Apple 使网页会话过期、主动撤销登录态或要求额外验证时，才需要重新通过浏览器获取 Cookie。

### 多 iCloud 账户

顶部账户选择器可在同一界面管理并切换最多 5 个 iCloud 账户。点击选择器右侧的账户管理按钮，可以添加、重命名或删除非主账户，并为每个账户单独选择全球或中国大陆区域。

升级前已有的数据会保留为“主账户”。新增账户保存在数据目录下的 `accounts/<account-id>/`，每个账户分别保存 Cookie、浏览器登录态、隐藏邮箱地址库、收件台邮件、IMAP/SMTP 配置及导出文件。切换账户后，页面和实时收件服务会一起切换到对应目录。

## 收件与发件

在 **设置** 中配置 IMAP 后即可接收转发邮件。iCloud Mail 推荐配置：

- IMAP 主机：`imap.mail.me.com`
- 端口：`993`
- SSL：开启
- 账户：完整 iCloud 邮箱地址
- 密码：Apple App 专用密码
- 收件箱：`INBOX`
- 已发送文件夹：`Sent Messages`
- 垃圾邮件文件夹：`Junk`
- 废纸篓文件夹：`Deleted Messages`

收件台可在 **收件箱 / 已发送 / 垃圾邮件** 之间切换。IMAP IDLE 监听收件箱变化；收到变化通知时会同步所有已配置文件夹，后台还会约每 60 秒执行一次全文件夹兜底同步，发件成功后也会立即唤醒同步。**同步邮件** 仍可用于手动刷新。“已发送文件夹”和“垃圾邮件文件夹”均为可选项，留空即可关闭对应视图；其他邮件服务可填写自己的实际文件夹名称。旧版 iCloud 配置会自动迁移为 `Sent Messages` 和 `Junk`。根据 [Apple 的 iCloud 邮件说明](https://support.apple.com/zh-cn/guide/icloud/mm6b1a2ced/icloud)，iCloud 会在 30 天后自动删除“垃圾邮件”中的邮件。

Apple 会在 IMAP 的已发送副本中保存主账户和内部中继地址，而不是直接写入隐藏发件地址。IC-VeilMail 会在发送时保存对应的本地路由；同步 iCloud 地址时，也会使用 Apple 返回的精确主账户、中继地址、隐藏地址和真实收件人映射还原旧邮件。无法解析时会显示“未识别”，不会把主账户误标为隐藏地址。

写信窗口提供两种发件方式：

- **自动隐藏**：使用已保存的 iCloud Cookie，只允许一个收件人，通过 iCloud 已认证的网页邮件上传链路支持普通附件，并由 iCloud 为该收件人创建或复用对应隐藏地址。发送前会显示 Apple 实际匹配的隐藏发件地址、收件人和附件摘要，只有确认后才发送；后端会在真正发送时再次校验该地址，防止预览后发生变化。Apple 没有提供任意选择已有隐藏地址的接口。发送成功后会尝试把发件地址写入本地地址列表；若本地写入失败，界面会明确提示但不会重复发送邮件。回复时使用本地邮件中保存的 Apple 中继路由，后端还会校验解析出的隐藏地址是否与原邮件一致。
- **SMTP**：使用单独配置的邮箱账户，支持抄送、密送、附件和正文图片。

首页的生成器提供 **常规保留 / 发件路由** 两种方式。常规保留受 Apple 的普通地址创建额度限制；发件路由会为支持 `+tag` 的基础收件邮箱生成唯一收件地址，并请求 Apple 为每条路由创建或复用邮件型隐藏地址。此过程只建立路由，不会实际发送邮件；生成的地址会按“已用”状态保存，因为它们已与对应收件路由绑定。单次最多处理 50 条，服务端限流仍以 Apple 实际返回为准。

发件路由和自动隐藏发信要求账户已启用 iCloud 邮件，并在“隐藏邮件地址”设置中将“转发给”设为该账户的 `@icloud.com` 邮箱或 iCloud 自定义域邮箱；仅转发到第三方邮箱时，Apple 会拒绝建立发件路由。参见 [Apple 的 iCloud.com 隐藏邮件地址说明](https://support.apple.com/zh-cn/guide/icloud/mmca4d729d79/icloud)。

需要第二种方式时再配置 SMTP：

- SMTP 主机：`smtp.mail.me.com`
- 端口：`587`
- 安全连接：`STARTTLS`
- 账户：完整 iCloud 邮箱地址
- 密码：Apple App 专用密码

隐藏邮件地址仍然不是 SMTP 登录账户。IC-VeilMail 的“隐藏地址”模式使用已认证的 iCloud 网页邮件会话；“SMTP”模式则使用 SMTP 设置中的真实邮箱账户发信。

QQ 邮箱等其他服务商只要提供 STARTTLS 或隐式 TLS 的 SMTP 服务也可以使用。请填写对应服务商的 SMTP 主机、端口、完整账户名及应用密码或授权码；实际发送限制仍由服务商决定。

富文本编辑器支持格式化文字与 GIF、JPEG、PNG、WebP 正文图片混排，可通过工具栏选择、剪贴板粘贴或拖放插图。正文图片使用兼容邮件客户端的 CID MIME 部件，而不是 Data URL。

IC-VeilMail 每封邮件最多添加 10 个文件，单文件及原始文件合计上限均为 14 MiB；SMTP 模式下，普通附件与正文图片共用该额度，为 MIME 编码后的 iCloud Mail 20 MB 邮件上限预留空间。

普通附件支持 SMTP 与自动隐藏两种发件模式；CID 正文图片仍仅支持 SMTP，暂未实现 Mail Drop。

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
- 隐藏地址发件依赖 iCloud 私有网页邮件接口，Apple 调整接口后可能需要同步更新。
- 凭据如有泄露，应立即在对应服务商处撤销。

## 来源与许可证

IC-VeilMail 基于 [rtunazzz/hidemyemail-generator](https://github.com/rtunazzz/hidemyemail-generator) 开发，保留原 Git 历史与 MIT 许可证。详见 [LICENSE](./LICENSE)。
