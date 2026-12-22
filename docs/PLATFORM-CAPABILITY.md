# QQ 官方机器人平台能力与 N-Guard 处理范围

本文概述 N-Guard 在 AstrBot QQ 官方机器人 WebSocket（`qq_official`）和 Webhook（`qq_official_webhook`）适配器上的使用前提和能力边界。QQ 开放平台、群设置与 AstrBot 适配器可能更新，实际行为以当前平台配置及接口响应为准。

## 使用前提

- WebSocket 从 AstrBot 4.24.2 起可用，通过长连接接收平台事件。
- Webhook 从 AstrBot 4.25.5 起可用。该版本开始在 AstrBot 层验证 QQ Webhook 事件签名。N-Guard 使用 AstrBot 已分发的事件。Webhook 需要 QQ 平台可访问的 HTTPS 回调和相应的事件订阅。
- 审核机器人未被提及的群消息需要 AstrBot 4.26.0 或更高版本，以及相应的 QQ 平台权限和群设置。Webhook 还需订阅普通群消息事件（`GROUP_MESSAGE_CREATE`）。[AstrBot 4.26.0 发行说明](https://github.com/AstrBotDevs/AstrBot/releases/tag/v4.26.0)
- 撤回他人消息、禁言和入群申请管理需要相应平台权限及机器人群角色。
- 使用大模型审核时，消息内容会发送给群配置所选的模型服务；本地审核规则可在不启用大模型的情况下运行。

## 消息接收与审核

N-Guard 只处理 AstrBot 实际收到并交给插件的群消息，不拉取加入插件前的聊天历史。

| 平台消息内容 | N-Guard 的处理范围 |
| --- | --- |
| 文本 | 可供本地规则和已启用的大模型审核使用。 |
| 卡片 | 使用事件中可取得的正文摘要和支持的结构化字段；未提供的卡片内容无法恢复。 |
| 引用、聊天记录和并行消息 | 检查平台事件中实际提供的文本片段。平台未投递的内容无法审核。 |
| 图片 | 可使用图片感知哈希、本地 OCR 或视觉模型。每种方式需按设置启用。 |
| 语音 | 可使用平台事件提供的语音转写文本；识别质量受平台转写结果影响。 |
| 视频和文件 | 插件不解码视频画面或文件正文。事件提供的文件名、摘要或其他文本可能参与审核。 |

QQ 官方机器人使用 Markdown 消息进行发送。N-Guard 的审核输入以平台投递的文本和结构化消息内容为准，不会收到 Markdown 渲染前的原始 Markdown 正文。

## 操作与权限

当前操作台支持发送文字或 Markdown 消息、在 Markdown 中提及多个指定成员、撤回指定消息、设置或解除成员禁言、移除单个群成员、查询群及机器人状态，并可在具备权限时人工处理入群申请。入群审批由管理员手动决定，插件不会自动批准申请。移除成员操作由后端严格确认，操作台固定只提交一个成员。

机器人能否执行具体操作取决于当前平台权限、群设置和机器人角色。平台拒绝请求时，以控制台展示的结果和错误信息为准。

「群成员」页面根据已收到的群消息积累成员资料，不是完整的 QQ 群成员名册。未发过言的成员可能不会显示，成员昵称、头像和角色也取决于平台事件提供的信息。Markdown @ 的手动成员标识只做格式校验，不要求先出现在这份名录中。成员标识必须属于当前群，最终渲染结果以 QQ 平台为准。

## 不能由插件补足的平台边界

- 未投递给机器人的群消息，以及插件启用前的群聊历史。
- 平台事件未提供的完整转发、附件或视频内容。
- 通过普通权限无法访问的完整群成员资料、成员枚举或其他未授权群管理接口。
- QQ 开放平台的移除群成员接口可能要求群管理员权限以及应用白名单或内邀资格，未满足时由平台返回权限错误。
- 平台不允许的撤回、禁言、主动发送或被动回复操作。

## 官方资料

- [QQ 机器人开放平台开发文档](https://bot.q.qq.com/wiki/develop/api-v2/)
- [群聊消息发送接口](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/server-inter/message/send-receive/send.md)
- [QQ 机器人 Markdown 消息与文本交互](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/type/markdown.html)
- [QQ 文本交互与 @ 标签](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/trans/text-chain.html)
- [群聊消息事件](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html)
- [获取群信息](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_info.get.html)
- [获取机器人在群内的状态](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_bot_state.get.html)
