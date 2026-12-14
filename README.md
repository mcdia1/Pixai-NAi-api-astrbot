# Pixai-NAi-api-astrbot

通过 PixAI 官方 API v2，在 QQ 个人号的群聊或私聊中生成图片和视频。图片和实际点数使用同一条消息发送。视频默认分别发送文字和视频，可按协议端实际表现启用混排。

## 安装与配置

需要 Python 3.12+、AstrBot 4.16+（4.x）、OneBot v11 的 `aiocqhttp` 适配器，以及可调用 PixAI API 的账户。图生视频需要 PixAI 会员。

1. 在 AstrBot WebUI 的插件管理中上传 `astrbot_plugin_pixai_gen.zip`。也可以把同名插件目录放进 AstrBot 的 `data/plugins/`，在 AstrBot 的 Python 环境中安装目录内 `requirements.txt`，再加载插件。若旧版首次安装时缺少 `data/plugins/` 或 `data/config/`，先在 AstrBot 数据目录中创建缺少的目录。
2. 进入插件配置，填写遮罩显示的 **PixAI API Key**。Key 由 AstrBot 保存到插件配置文件。
3. 在插件详情里打开 **PixAI 管理**（旧版插件页面显示为 **manage**）。AstrBot 4.16 等尚未提供独立插件页面的版本，可以通过 WebUI 的 **插件配置** 表单修改设置。PixAI 模型页面 URL 的最后一段是版本 ID。
4. 按需添加 LoRA 及组合、选择画幅或成对填写精确宽高，并修改图片批量、视频时长和音轨。可用「检查底模与尺寸」查询 PixAI 元数据，再保存。该检查不会创建生成任务。

API Key 入口及获取方式见 [PixAI API 权限说明](https://platform.pixai.art/en/docs/quick-start/enroll-in-api)。模型搜索结果使用最新可用版本。需要较早版本时，可在 PixAI 页面选定版本后手工填入 ID。

## QQ 指令

| 指令 | 用途 |
| --- | --- |
| `/pixai 一片晨雾笼罩的森林` | 按默认设置文生图 |
| `/pixai 森林 --model haruka --preset scenery --ar 9:16` | 选模型别名、LoRA 组合与画幅 |
| `/pixai 森林 --lora watercolor:0.8,detail:0.5` | 指定 LoRA 别名，可覆盖各自权重 |
| `/pixai 森林 --lora none` | 本次关闭默认 LoRA |
| `/pixvideo 镜头缓慢推进` | 附带或回复一张图，或复用你在当前会话中最近生成的一张图 |
| `/pixmodels`、`/pixloras` | 查看已配置的别名和组合 |
| `/pixstatus` | 管理员查看本地队列与未确认的 PixAI 任务名额 |
| `/pixrelease <名额编号>` | 管理员在 PixAI 后台核实任务已经结束或从未创建之后，释放对应的本地名额 |

将图片参数写在提示词末尾。`--ar` 覆盖默认精确宽高，改用画幅加分辨率档位。`--lora` 和 `--preset` 二选一。默认 LoRA 和组合按列表顺序应用。自定义触发词留空时由 PixAI 使用 LoRA 自带触发词。QQ群里的结果会在原群回复并 @ 触发者，私聊结果回到原私聊。入口前缀使用 AstrBot 的唤醒配置。

## 部署细节

- 首帧优先选命令附图，其次选回复中的图片，最后使用同一会话、同一发送者最近一次成功图像任务的首个 `mediaId`。这个 ID 在插件进程内保留最多 8 小时，仍受 PixAI 的媒体保存期限限制。附图接受协议端提供的公网 PNG、JPEG 或 WebP 地址，单图最多 20 MiB。
- 视频 MP4 会下载到插件数据目录，最多 100 MiB。默认由 QQ 协议端通过 PixAI 临时地址取回视频。若协议端无法访问该地址，在管理页切换为共享路径模式，并保证 AstrBot 与 NapCat 或 Lagrange 在同一绝对路径下都可读取插件数据目录。共享路径视频保留约 1 小时供协议端读取。
- 如果 AstrBot 访问 PixAI 需要代理，可在 AstrBot 的网络配置中设置 HTTP 代理。插件通过该代理访问 PixAI API、上传首帧和下载 PixAI 结果，QQ 附图仍由 AstrBot 直接访问。
- 轮询至少间隔 1.5 秒，短暂 404 和可恢复的网络错误使用退避。最多保留 10 个尚未确认终态的远端任务名额。超时和重载后，插件继续查询已有 ID 的任务以回收名额。重载会结束本地待处理请求及结果投递。创建结果未知时需管理员在 PixAI 后台核实后释放名额。多个机器人或程序共用账号时，PixAI 服务端统一执行账号队列限制。
- 点数来自 `completed` 响应里的 `paidQuota`，有效的 `0` 会正常显示。失败、取消及提交结果未知时，扣点和退款以 PixAI 后台记录为准。
- 配置使用 AstrBot 的 `data/config/astrbot_plugin_pixai_gen_config.json`。任务名额和临时媒体位于 AstrBot 的 `data/plugin_data/astrbot_plugin_pixai_gen/`。插件日志只记录固定状态和异常类型。AstrBot 宿主和 QQ 协议端的原始消息日志由各自的设置控制。

## 目录

```text
astrbot_plugin_pixai_gen/
├── __init__.py
├── main.py
├── settings.py
├── pixai_client.py
├── job_state.py
├── metadata.yaml
├── _conf_schema.json
├── requirements.txt
├── README.md
├── pages/manage/         # 旧版 AstrBot 插件页面
└── views/
    └── manage/
        ├── index.html
        ├── style.css
        └── app.js
```

## 接口资料

- [PixAI 创建图像任务](https://platform.pixai.art/en/docs/api-v2/image/createImage)
- [PixAI 查询任务与点数](https://platform.pixai.art/en/docs/api-v2/task/getTask)
- [PixAI 图生视频](https://platform.pixai.art/en/docs/quick-start/examples/image-to-video)
- [AstrBot 插件页面 Bridge](https://docs.astrbot.app/dev/star/guides/plugin-views/bridge.html)
