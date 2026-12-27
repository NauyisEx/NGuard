"""功能包 —— 所有可插拔功能的登记处。

**加一个功能只需要两步：**

1. 在本目录新建一个文件，写 ``provide(ctx)``（声明服务，可选）
   与 ``install(ctx)``（挂载扩展点，可选）；
2. 在下面的 ``BUILTIN_FEATURES`` 里加一行。

主干（``main.py`` / ``core/``）一行都不用改。

**装配顺序有意义**，分两类：

* ``provide`` 阶段：所有功能的 provide 先按列表顺序执行，服务按声明顺序解析，
  因此后面的工厂可以读到前面已解析出的服务；
* ``install`` 阶段：扩展点按列表顺序挂载，因此**阶段顺序 = 列表顺序**。

如果某个功能发现"必须改主干才能实现"，那说明扩展点设计有缺口 ——
正确做法是**先补扩展点**，而不是把逻辑塞进主干。
"""

from __future__ import annotations

from core.features import FeatureSpec

from .backfill_feature import BACKFILL_FEATURE
from .builtin_rules_feature import BUILTIN_RULES_FEATURE
from .cache_feature import CACHE_FEATURE
from .command_catalog import COMMAND_CATALOG_FEATURE
from .commands_feature import COMMANDS_FEATURE
from .context_feature import CONTEXT_FEATURE
from .core_feature import CORE_FEATURE
from .group_feature import GROUP_FEATURE
from .groupmeta_feature import GROUPMETA_FEATURE
from .image_command_feature import IMAGE_COMMAND_FEATURE
from .image_feature import IMAGE_FEATURE
from .ocr_feature import OCR_FEATURE
from .judge_trace_feature import JUDGE_TRACE_FEATURE
from .maintenance_feature import MAINTENANCE_FEATURE
from .members_feature import MEMBERS_FEATURE
from .mention_feature import MENTION_FEATURE
from .moderation_feature import MODERATION_FEATURE
from .pairing_feature import PAIRING_FEATURE
from .platform_feature import PLATFORM_FEATURE, SUPPORTED_PLATFORMS
from .raw_feature import RAW_ARCHIVE_FEATURE
from .regex_feature import REGEX_FEATURE
from .report_feature import REPORT_FEATURE
from .services_feature import SERVICES_FEATURE
from .selftest_feature import SELFTEST_FEATURE
from .startup_checks import STARTUP_CHECKS_FEATURE
from .truncation_feature import TRUNCATION_FEATURE
from .trace_feature import TRACE_FEATURE
from .webui_feature import WEBUI_FEATURE
from .wordlist_feature import WORDLIST_FEATURE

__all__ = [
    "BACKFILL_FEATURE",
    "BUILTIN_RULES_FEATURE",
    "BUILTIN_FEATURES",
    "CACHE_FEATURE",
    "COMMAND_CATALOG_FEATURE",
    "COMMANDS_FEATURE",
    "CONTEXT_FEATURE",
    "CORE_FEATURE",
    "GROUP_FEATURE",
    "GROUPMETA_FEATURE",
    "IMAGE_COMMAND_FEATURE",
    "IMAGE_FEATURE",
    "OCR_FEATURE",
    "JUDGE_TRACE_FEATURE",
    "MAINTENANCE_FEATURE",
    "MEMBERS_FEATURE",
    "MENTION_FEATURE",
    "MODERATION_FEATURE",
    "PAIRING_FEATURE",
    "PLATFORM_FEATURE",
    "RAW_ARCHIVE_FEATURE",
    "REGEX_FEATURE",
    "REPORT_FEATURE",
    "SERVICES_FEATURE",
    "SELFTEST_FEATURE",
    "STARTUP_CHECKS_FEATURE",
    "SUPPORTED_PLATFORMS",
    "TRACE_FEATURE",
    "TRUNCATION_FEATURE",
    "WEBUI_FEATURE",
    "WORDLIST_FEATURE",
]

#: 内置功能清单。装配顺序 = 列表顺序。
BUILTIN_FEATURES: tuple[FeatureSpec, ...] = (
    # services 必须最先：它提供 store / notifier / llm / clock，
    # 后面的功能（尤其是 core 的阶段）都要读这些服务。
    SERVICES_FEATURE,
    # platform 提供 platforms / event_dedup 服务（按事件取端口）。
    PLATFORM_FEATURE,
    # core 提供 5 个核心阶段（采集→判定→决策→处置→记录）。
    CORE_FEATURE,
    # truncation 把「未完整送审 → 提醒管理员」阶段**插在 collect 之后**
    # （用 after= 定位），并提供 truncation_notice 服务。
    # 必须排在 core 后面 —— 锚点 collect 得先存在；且它读的就是采集产出的信号。
    # ⚠️ 它的设计前提是「检测在采集、通知给管理员，而不是告诉模型」——
    # 见 features/truncation_feature.py 的模块说明。
    TRUNCATION_FEATURE,
    # raw_archive 把「原始消息落盘」阶段**插在 collect 之后**，并提供 raw_archive 服务。
    # 留痕要尽早落下（判定失败时也要有原始数据可查），锚点 collect 由 core 提供，
    # 因此必须排在 core 后面。
    #
    # ⚠️ **别把"排得靠前"当成"一定在所有短路之前"**（2026-10-17 更正）：
    # 多个功能共用 `after="collect"` 这一个锚点，而装配规则是"后注册的更靠近锚点"
    # （见 core/features.py 的 add_stage），所以注册更晚的 wordlist / image_hash
    # 会把本阶段往后挤。实测最终顺序里 **image_dedup 在 raw_archive 之前** ——
    # 光靠这里的先后，兜不住"被阶段短路拦下的消息"。
    # 那半边由 core/pipeline.py 的**短路分支**统一补落盘（清单在 core/raw_sink.py）。
    RAW_ARCHIVE_FEATURE,
    # context 把上下文采集**插在 collect 之后**（用 after= 定位），
    # 因此必须排在 core 后面 —— 锚点得先存在。
    CONTEXT_FEATURE,
    # image 把图片哈希阶段**插在 collect 之后**，并提供 media / image_blacklist 服务。
    IMAGE_FEATURE,
    # ocr 提供图片文字本地 OCR 服务；必须在 wordlist 之前 —— 词表阶段要用它。
    OCR_FEATURE,
    # image_command 提供「最近带图消息」缓存，并挂一条群内拉黑命令。
    # 必须排在 image 之后：图片哈希阶段要往这个缓存里写（运行期读 extra 服务）。
    IMAGE_COMMAND_FEATURE,
    # cache 提供 dedup 服务、**追加** dedup_write 阶段，
    # 并把 image_dedup 阶段**插在 `vision_prepare` 之前**（图片复读要在算出哈希之后才能判断，
    # 又要早于归一化 —— 命中时连归一化那点 CPU 都省掉）。
    # ⚠️ 这里原先写的是"插在 image_hash 之后"，与实际锚点不符（2026-10-17 更正）。
    # ⚠️ 必须排在 image 之后 —— 锚点 `vision_prepare` 得先存在，否则装配期直接报错（不静默）。
    CACHE_FEATURE,
    # 自定义正则与系统内置规则先提供服务，由本地匹配阶段统一调用。
    REGEX_FEATURE,
    BUILTIN_RULES_FEATURE,
    # 词表在图片哈希之后、图片去重之前执行，OCR 复用已下载的图片。
    WORDLIST_FEATURE,
    # members 提供「群成员名录」服务：从消息里积累见过的成员，
    # 供面板按群勾选批量设置免审。必须排在 services 之后（要读 store）。
    MEMBERS_FEATURE,
    # judge_backfill 是断网补偿判定（补判）：断网期间模型判不了的消息先入队，
    # 网络恢复后由后台任务补判并按结果照常处置。它需要 store（队列）与
    # llm / notifier / platforms（补判要用），因此排在 services / platform / core 之后。
    # ⚠️ 它提供的阶段（backfill_enqueue）由 core_feature 挂在 `record` 之后，
    # 本功能只**注册后台任务** —— 后台任务在装配完成之后才启动，此时
    # ctx.stages / ctx.policy_layers 已经齐全（见 install 里的列表引用说明）。
    BACKFILL_FEATURE,
    # maintenance 注册后台清理任务。
    MAINTENANCE_FEATURE,
    # group 注入策略层 + 三条群内管理命令（**完全靠公开扩展点**实现）。
    GROUP_FEATURE,
    # mention 挂 6 条 @ 成员授权命令（免审用本群 group_policies，管理员用全局
    # admin_ids）。放在 group 之后：它运行期读 group_policies 服务，运行期才需要。
    MENTION_FEATURE,
    # moderation 挂三条**会调用平台**的群内管理命令（引用撤回 / 禁言 / 解禁）。
    # 放在 mention 之后：它复用 mention 那份 @ 解析（一次 @ 多人 + 上限播报），
    # 运行期才 import，但顺序上先有 mention 更符合依赖方向。
    MODERATION_FEATURE,
    # groupmeta 提供群资料服务（面板显示群名/接收设置；未开通时如实降级）。
    # 依赖 store / platforms / clock，因此必须排在 services 与 platform 之后。
    GROUPMETA_FEATURE,
    # pairing 提供群绑定服务（控制台生成绑定码 → 群内发码 → 自动识别）。
    PAIRING_FEATURE,
    COMMANDS_FEATURE,
    # command_catalog 把命令清单包成服务，供面板「群内命令」页与群内管理员提示共用。
    # 放在 commands 之后即可 —— 它运行期才读注册表。
    COMMAND_CATALOG_FEATURE,
    # startup_checks 要读**已加载的分群策略**，才能回答“这套配置到底会不会拦截到东西”。
    # 读全局值是错的：judge_provider_id / notify_email_to 这些字段按群配置，
    # 全局那份不参与决策。所以它必须排在 group / groupmeta 之后。
    STARTUP_CHECKS_FEATURE,
    # trace 把「这条消息到底去哪了」写进日志（判定结果 + 处置结果）。
    # 它挂在 act 之后 —— 锚点 act 由 core 提供，所以必须排在 core 之后。
    # 之所以要做成功能而不是塞进主干：主干只留一行接线（见 core/trace.py）。
    # 判定留痕：把大模型返回的原文与解析结果落库（挂在 judge 之后）。
    # 排在 trace 之前 —— 两者都在 act/judge 之后，但"判定留痕"先于"消息去向留痕"
    # 更符合排查顺序（先看模型说了什么，再看处置结果）。
    JUDGE_TRACE_FEATURE,
    # 群成员举报：命令执行时复用已装配的规则、动作和阶段，因此排在它们之后。
    REPORT_FEATURE,
    TRACE_FEATURE,
    # webui 最后：它注册面板路由，不参与消息处理
    WEBUI_FEATURE,
    # selftest 提供「测试面板」的后端路由（跑一条消息的完整判定）。
    # 它读的是运行期的 pipeline（由主干注入的可调用对象），因此**只要求排在
    # core 之后**（阶段要已装配）；放最后最省心。
    SELFTEST_FEATURE,
)
