# TokenPlus 价格监控

监控 TokenPlus 模型页中各服务商的价格变动，通过免费通知渠道提醒。全部运行在 GitHub Actions 的 Public 仓库中，不需要服务器，也不需要付费服务。

当前监控目标：

- `DeepSeek V4.1 Flash 1214`
- `TeleAI Xing4.1-Preview`
- `Tencent HY4 Flash`
- `Hy4.1 Flash`

可在 `config.json` 中继续添加更多模型页面。

## 监控什么

每次抓取会解析页面内嵌数据，对比以下结构（不依赖页面展示文案）：

| 对比项 | 说明 |
| --- | --- |
| 新增 / 下架供应商 | 以 `providerSlug` 识别，不依赖排序 |
| 基础价 | 非缓存输入、缓存命中、输出的原价与折后价 |
| 折扣调整 | `ratio_percent`（实付比例）变化 |
| 原厂参考价 | 模型原厂的参考价变化 |
| 分时价格 | 按“时段名称（如高峰）”分别保存并对比，价格真正变化才会提醒 |

不参与对比的内容：

- 峰谷 / 时段切换本身：基础价与各时段价都从“全时段价格表”读取，不依赖页面当前展示的时段，切换时间到达时快照不会改变
- 时段起止时间、排期变化
- 延迟、吞吐、可用性等性能指标
- 页面排序、参考时间戳、折扣活动 ID、档位内部 ID

## 仓库结构

```
config.json                 监控目标列表
monitor.py                  抓取、解析、对比、通知（仅用 Python 标准库）
state.json                  最近一次成功快照（由 Action 自动更新）
.github/workflows/monitor.yml  定时任务
```

## 添加监控目标

编辑 `config.json`，在 `targets` 中追加条目：

```json
{
  "id": "唯一标识，建议用模型 slug",
  "name": "通知里显示的名称",
  "adapter": "tokenplus",
  "url": "模型页完整地址"
}
```

- `id` 必须唯一且之后不要随意修改，否则会被当作新目标重新建立基线。
- 目前只内置了 `tokenplus` 解析器；其它网站结构不同，需要另写适配后再把 `adapter` 指过去。
- 新增目标后的第一次运行只建立基线，不发送变动提醒。

## 通知渠道

仓库当前只启用了 **ntfy** 通知，不会创建 GitHub Issue。

其它免费渠道可按需添加，配置位置：仓库页面 **Settings → Secrets and variables → Actions → New repository secret**。配置任意一组或多组，所有已配置渠道都会收到通知。

### GitHub Issue（可选，默认关闭）

当前工作流没有启用该渠道。如需开启，在 `.github/workflows/monitor.yml` 中：

1. 在 `permissions` 下加入 `issues: write`。
2. 在 `Fetch and compare prices` 步骤的 `env` 下加入：

```yaml
ISSUES_REPO: ${{ github.repository }}
ISSUES_TOKEN: ${{ github.token }}
ISSUES_ASSIGNEE: ${{ github.repository_owner }}
```

开启后，每次变动、抓取异常、恢复和测试通知都会新建一个 Issue 并指派给仓库所有者。不需要时删掉上述配置即可。

### 企业微信群机器人

添加密钥 `WECOM_WEBHOOK`，值为群机器人 Webhook 地址。在企业微信群里通过“添加群机器人”获取。

### 飞书群机器人

- `FEISHU_WEBHOOK`：群机器人 Webhook 地址。
- `FEISHU_SECRET`（可选）：仅当机器人开启了“签名校验”时填写。

### 钉钉群机器人

- `DINGTALK_WEBHOOK`：群机器人 Webhook 地址。
- `DINGTALK_SECRET`（可选）：仅当机器人使用“加签”安全设置时填写。

### ntfy（无需注册，App 免费）

1. 生成一个足够随机的 topic（建议 32 位十六进制）：`openssl rand -hex 16`。
2. 在仓库添加密钥 `NTFY_TOPIC`，值为该随机字符串。
3. `NTFY_SERVER`（可选）：默认 `https://ntfy.sh`，可填自建服务地址。
4. 手机安装 ntfy App，订阅同一个 topic。

注意：ntfy.sh 的公共 topic 知道名字的人都能看到内容，务必使用随机 topic，不要使用可猜测的短名称；国内网络可达性建议先测试。

### 邮件

- `SMTP_HOST`：例如 QQ 邮箱 `smtp.qq.com`、163 邮箱 `smtp.163.com`。
- `SMTP_PORT`：SSL 一般 `465`；STARTTLS 常用 `587`。
- `SMTP_USER`：发件邮箱账号。
- `SMTP_PASS`：邮箱 SMTP 授权码（不是登录密码）。
- `SMTP_FROM`（可选）：发件地址，默认同 `SMTP_USER`。
- `MAIL_TO`：收件地址，多个用英文逗号分隔。

## 通知样式

通知正文使用 Markdown，便于在 ntfy App 中阅读：

- `##` 标题区分价格变动、抓取异常、监控恢复
- 模型、时间、页面信息加粗展示，页面地址为可点击链接
- 变动明细使用无序列表，供应商名称加粗，调价后的新值加粗高亮
- 多个目标同时异常合并为一条「抓取异常（N 个目标）」，同时恢复合并为一条「监控已恢复（N 个目标）」
- 末尾使用引用块说明忽略项与测试标记

ntfy 通过 JSON 发布并设置 `markdown: true`，点击通知会打开对应模型页。企业微信机器人和钉钉机器人使用 Markdown 消息；飞书和邮件等不支持 Markdown 的渠道会自动去除标记并按纯文本发送。

## 测试通知

1. 打开仓库 **Actions → TokenPlus Price Monitor → Run workflow**。
2. 勾选 `test_notify`，点击运行。
3. 运行结束后，已配置的通知渠道会收到一条标题为 `测试通知｜...`、正文与真实价格变动相同格式的示例消息，标题和末尾会标注测试。当前只配置了 ntfy，因此不会创建 Issue。
4. 测试运行不会修改 `state.json`。

如果尚未配置任何通知渠道，测试命令会报错提示先完成配置。

## 定时任务与状态

- 定时规则为 `4,19,34,49 * * * *`（UTC），即每 15 分钟运行一次。GitHub 的 cron 可能延迟几分钟，这是正常现象。
- 只有 `state.json` 发生实际变化时才提交回仓库；无变化不会产生提交。
- 每 7 天会更新一次 `state.json` 中的 `heartbeat` 并提交，避免公开仓库 60 天无活动被 GitHub 自动停用定时工作流。
- 若所有已配置渠道都发送失败，本次状态不会写入，下一次运行会重试，避免漏报。当前仅启用 ntfy，如 ntfy 不可用，可改配企业微信、飞书、钉钉、邮件，或按需开启 GitHub Issue。
- 抓取或解析失败时保留上次快照；**同一目标连续失败 3 次**才发送一次异常提醒（阈值由 `config.json` 的 `error_notify_threshold` 控制）。偶发的一两次失败只记录不通知，恢复后也不会补发恢复提醒；只有发送过异常提醒的故障恢复时才发送一次恢复提醒，不会反复刷屏。

## 本地运行

需要 Python 3.10+，无需安装任何依赖：

```bash
python3 monitor.py                 # 抓取并对比，必要时发送通知、写 state.json
python3 monitor.py --dry-run       # 只打印本次会发送的通知，不发送、不写状态
python3 monitor.py --test-notify   # 发送测试通知（需要先配置环境变量）
```

通知环境变量与上面的 Secrets 名称一致，例如：

```bash
WECOM_WEBHOOK='https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...' \
python3 monitor.py --test-notify
```

## 注意事项

- 仓库是 Public，`state.json` 和价格历史提交对所有人可见；请勿把 Webhook、邮箱授权码等写入任何文件，只放在 GitHub Secrets 中。
- 请保持合理的抓取频率。每 15 分钟一次对单个模型页的请求量很小；不建议改成 1 分钟级。
- 目标网站改版可能导致解析失败。此时会收到异常提醒，需要按新结构更新 `monitor.py` 的解析逻辑。
- GitHub Actions 的定时任务不保证准点执行；如果需要秒级或分钟级严格实时提醒，本方案不适用。
