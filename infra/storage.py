"""SQLite 持久化 —— 违规记录与计数。

为什么用 SQLite 而不是 JSON 文件
--------------------------------
本插件要做「累计违规 → 升级处置」，需要按时间窗查询、需要并发安全的写入。
旧项目用 JSON 落盘，于是不得不自己实现"原子写 + 节流 + 上限 LRU"，
而这三件事各自都出过 bug。

SQLite 是标准库自带（``sqlite3``），不引入任何第三方依赖，
却把这三件事一次性解决了。

线程模型
--------
``sqlite3`` 是同步的，直接调用会阻塞事件循环。因此所有数据库操作都通过
:func:`asyncio.to_thread` 丢到线程池，并用一把锁串行化 —— 单连接 + 串行
在插件这个量级下完全够用，也避免了"连接池没管好导致 database is locked"。

**所有方法都不抛异常**：持久化失败绝不能影响审核主流程。
"""

from __future__ import annotations

import asyncio
import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from core.log import get_logger
from infra.storage_actions import ActionEvidenceMixin
from infra.storage_admin_audit import AdminAuditMixin
# 删除审计（2026-11-02）：记录所有批量删除/清理动作，解决“数据没了但没线索”。
from infra.storage_deletion_audit import DeletionAuditMixin
# 断网补判队列（judge_backfill）的读写逻辑在独立模块（本文件已超行数预算）。
from infra.storage_backfill import BackfillMixin
from infra.storage_judge import JudgeCallMixin
# 总览页「今天四张卡」的聚合查询（本文件已超行数预算，按纪律拆模块）。
from infra.storage_stats import OverviewStatsMixin
# 判定留痕（judge_calls）：读写都在独立模块，宿主只登记混入。
from infra.storage_binding_platform import GroupBindingPlatformMixin
from infra.storage_dedup import DedupCacheMixin
from infra.storage_groupmeta import GroupMetaMixin
from infra.storage_group_admins import GroupAdminMixin
from infra.storage_hashes import SCOPE_GLOBAL, ImageHashMixin
from infra.storage_imagelists import (
    ImageListMixin,
    migrate_image_lists_v1,
    migrate_image_lists_v2,
)
from infra.storage_join import JoinRequestMixin, migrate_join_requests_v2
from infra.storage_members import GroupMemberMixin
from infra.storage_pairings import GroupBindingMixin
from infra.storage_policies import GroupPolicyMixin
from infra.storage_raw import RawMessageMixin
from infra.storage_settings import PluginSettingsMixin
from infra.sqlite_read import ReadBudgetExceeded, ReadCancelled, read_connection, read_snapshot
from infra.sqlite_pagination_count import exact_page_count
from infra.storage_pagination_stats import initialize_pagination_stats
# v0.69.0：用户文本资产（繁简补充表等）—— 从插件目录内的文本文件迁入 DB，升级不丢。
from infra.storage_user_assets import UserAssetMixin
# 新词表系统（三表 + 迁移）：读写与迁移逻辑都在独立模块（本文件已超行数预算）。
from infra.storage_wordlists import (
    WordListDefMixin,
    migrate_wordlists_v2,
)
from infra.storage_regexlists import RegexListMixin
from infra.storage_builtin_rules import (
    BuiltinRuleMixin,
    ensure_builtin_configs,
    migrate_builtin_rules_from_wordlist,
)
from infra.local_rules_migration import migrate_legacy_regex_settings
# OCR 结果（每图一条，供盘查；保留期跟随 raw）
from infra.storage_ocr import OcrResultMixin
# 一次性配置值迁移：逻辑在独立模块（本文件已超 400 行预算，按纪律不再往里堆）。
from infra.settings_migration import (
    migrate_moderation_actions, migrate_removed_settings, migrate_settings_defaults,
)
from infra.storage_words import (
    KV_WORDLIST_VERSION,
    WORD_KIND_BLACKLIST,
    WORD_KIND_DANGEROUS,
    WORD_KIND_SENSITIVE,
    WORD_KINDS,
    WordListMixin,
)
from core.models import MessageEnvelope

_log = get_logger()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS violations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           REAL    NOT NULL,
    platform     TEXT    NOT NULL,
    platform_id  TEXT    NOT NULL,
    group_ref    TEXT    NOT NULL,
    sender_ref   TEXT    NOT NULL,
    sender_name  TEXT    NOT NULL DEFAULT '',
    message_id   TEXT    NOT NULL DEFAULT '',
    severity     INTEGER NOT NULL DEFAULT 0,
    category     TEXT    NOT NULL DEFAULT '',
    reason       TEXT    NOT NULL DEFAULT '',
    rules        TEXT    NOT NULL DEFAULT '',
    text         TEXT    NOT NULL DEFAULT '',
    dry_run      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_violations_sender
    ON violations (platform_id, group_ref, sender_ref, ts);
CREATE INDEX IF NOT EXISTS idx_violations_ts ON violations (ts);
-- 面板筛选、定位都按群和递增记录 ID 查询。复合索引让按群分页能用窄索引跳到记录，
-- 时间计数则能按群 + 时间范围查找。SQLite 可反向扫描 id，无需另建 ASC/DESC 两份。
CREATE INDEX IF NOT EXISTS idx_violations_group_id
    ON violations (group_ref, id);
CREATE INDEX IF NOT EXISTS idx_violations_group_ts
    ON violations (group_ref, ts);
CREATE TABLE IF NOT EXISTS image_blacklist (
    hash       TEXT NOT NULL,
    scope      TEXT NOT NULL,
    created_at REAL NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    phash      TEXT NOT NULL DEFAULT '',
    -- 来源群（"拉黑动作发生的那个群"）。''=不知道 / 历史数据 / 面板全局操作。
    -- ⚠️ 与 scope 是**两个不同的问题**：scope 才是"这条在哪些群生效"，见
    -- infra/storage_hashes.py 的 add_image_hash docstring。
    source_ref TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (hash, scope)
);
CREATE INDEX IF NOT EXISTS idx_image_blacklist_scope ON image_blacklist (scope);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS group_members (
    platform_id  TEXT    NOT NULL,
    group_ref    TEXT    NOT NULL,
    sender_ref   TEXT    NOT NULL,
    sender_name  TEXT    NOT NULL DEFAULT '',
    last_role    TEXT    NOT NULL DEFAULT '',
    first_seen   REAL    NOT NULL,
    last_seen    REAL    NOT NULL,
    messages     INTEGER NOT NULL DEFAULT 0,
    member_nickname TEXT NOT NULL DEFAULT '',
    sender_avatar TEXT NOT NULL DEFAULT '',
    profile_observed_at REAL NOT NULL DEFAULT 0,
    profile_source TEXT NOT NULL DEFAULT '',
    role_observed_at REAL NOT NULL DEFAULT 0,
    role_source TEXT NOT NULL DEFAULT '',
    profile_message_at REAL NOT NULL DEFAULT 0,
    role_message_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (platform_id, group_ref, sender_ref)
);
CREATE INDEX IF NOT EXISTS idx_group_members_group
    ON group_members (group_ref, last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_group_members_group_sender_recent
    ON group_members (group_ref, sender_ref, last_seen DESC, messages DESC, platform_id ASC);

CREATE TABLE IF NOT EXISTS raw_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           REAL    NOT NULL,
    message_ts   REAL    NOT NULL DEFAULT 0,
    platform     TEXT    NOT NULL DEFAULT '',
    platform_id  TEXT    NOT NULL DEFAULT '',
    group_ref    TEXT    NOT NULL DEFAULT '',
    sender_ref   TEXT    NOT NULL DEFAULT '',
    sender_name  TEXT    NOT NULL DEFAULT '',
    message_id   TEXT    NOT NULL DEFAULT '',
    message_type INTEGER NOT NULL DEFAULT 0,
    quote_ref    TEXT    NOT NULL DEFAULT '',
    payload      TEXT    NOT NULL DEFAULT '',
    rendered     TEXT    NOT NULL DEFAULT '',
    extra        TEXT    NOT NULL DEFAULT '',
    truncated    INTEGER NOT NULL DEFAULT 0,
    --: 方向：'in' = 机器人**收到**的（审核留痕的主体）；
    --: 'out' = 机器人**发出**的（2026-10-06 新增）。
    --: ⚠️ 必须区分：两者在「原始记录」页与统计口径里含义完全不同，
    --: 混在一起会让"审核留痕"看起来比实际完整得多。
    direction    TEXT    NOT NULL DEFAULT 'in',
    --: 撤回留痕（v0.62.3 新增）：**撤回请求被平台接受**的时刻（epoch 秒）。
    --: ``0`` = 没撤回成功过（也是老库升级后的默认）⇒ 语义与升级前的所有历史行一致。
    --:
    --: ⚠️ 口径必须写清（本项目栽过）：它表示"平台**收了**这个撤回请求"，
    --: **不等于**"消息一定从群里消失了"。所以列名与值都按"接受时刻"记，
    --: 播报文案也从不写"已删除"。
    --:
    --: 为什么要留痕（2026-10-13 用户实测反馈）：撤回成功后若本地不留标记，
    --: 「按被引用那条的**正文**反查」会把**已经撤掉的**消息再匹配出来 ⇒
    --: 明明撤过了，下次还报"匹配到 N 条"，用户看到的就是"撤了跟没撤一样"。
    --: ⇒ 反查必须能排除已撤回的行（见 ``RawMessageMixin._find_by_content``）。
    --:
    --: 位置刻意放在**最后**：``ALTER TABLE ADD COLUMN`` 只能追加到末尾，
    --: 这样"全新安装"与"从旧版升级"两条路的列序**完全一致**，便于对拍。
    recalled_at  REAL    NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_raw_messages_ts ON raw_messages (ts);
CREATE INDEX IF NOT EXISTS idx_raw_messages_group ON raw_messages (group_ref, id);
-- 清理页按最近活跃时间选群。该覆盖索引让每群 MAX(ts) 使用窄索引查找，
-- 避免在主连接锁内扫描大表与正文 payload。
CREATE INDEX IF NOT EXISTS idx_raw_messages_group_ts ON raw_messages (group_ref, ts);

-- 复读 / 同图去重缓存（2026-10-09 由纯内存改为**落盘**）。
--
-- 为什么必须落盘：图片缓存的 TTL 默认就是 **30 天**（设计意图明写
-- 「表情包长期重复出现」），而复读窗口也是小时级 —— 但缓存只在内存里，
-- **一重启就归零**，于是那些本该被"判定过、不必再审"的消息被重新送审，
-- 直接变成模型费用。用户原话：「这样我一重启机器人缓存就没了，这显然会提高我的成本」。
--
-- ⚠️ 这张表**只存不可逆指纹**（群键 / 消息键都是 sha256 派生值），
-- 不存消息文本、不存图片字节、不存附件地址 —— 与 features/recent_images.py
-- 的隐私约束同一条线。它既不能还原内容，也不比 raw_messages 更敏感。
CREATE TABLE IF NOT EXISTS dedup_cache (
    -- 'text' = 复读去重／'image' = 同图（感知）去重。两张桶的参数不同，
    -- 必须分开存，否则"哪边的 TTL 在生效"查不出来。
    kind       TEXT NOT NULL,
    -- 群键（``platform_id|group_ref``）
    bucket     TEXT NOT NULL,
    -- 消息键（含内容指纹；见 infra/dedup.py 的 _keys/_image_key）
    entry_key  TEXT NOT NULL,
    stored_at  REAL NOT NULL,
    hits       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, bucket, entry_key)
);
CREATE INDEX IF NOT EXISTS idx_dedup_cache_age ON dedup_cache (kind, stored_at);

CREATE TABLE IF NOT EXISTS word_lists (
    kind       TEXT    NOT NULL,
    word       TEXT    NOT NULL,
    scope      TEXT    NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    source     TEXT    NOT NULL DEFAULT 'manual',
    created_at REAL    NOT NULL,
    PRIMARY KEY (kind, word, scope)
);
CREATE INDEX IF NOT EXISTS idx_word_lists_kind ON word_lists (kind, scope, enabled);

CREATE TABLE IF NOT EXISTS group_policies (
    group_ref  TEXT NOT NULL,
    field      TEXT NOT NULL,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (group_ref, field)
);

CREATE TABLE IF NOT EXISTS group_bindings (
    code_hash   TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    declared_no TEXT NOT NULL DEFAULT '',
    group_ref   TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL,
    bound_at    REAL NOT NULL DEFAULT 0,
    bound_by    TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL DEFAULT '',
    -- 这条绑定是在**哪个机器人实例**上消费的（AstrBot 的 platform_id）。
    -- 为什么记它：QQ 开放平台「不同 bot 的群 openid 不相同」，同一个群在不同
    -- 机器人下是**两个不同的群**；绑定时记下实例，面板才能回答"这个群属于哪个机器人"。
    -- 历史记录留空串，由上层在"只有一个实例"时回填（见 storage_pairings 的说明）。
    platform_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_group_bindings_group ON group_bindings (group_ref, status);

-- 插件设置：面板直接读写它，不再依赖 AstrBot 的插件配置页
CREATE TABLE IF NOT EXISTS plugin_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL DEFAULT 0
);

-- 用户文本资产（v0.69.0）：目前是繁简补充表。存原始文本，面板回显 + 逐行报错用。
CREATE TABLE IF NOT EXISTS user_assets (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL DEFAULT 0
);

-- 群资料：从 QQ 开放平台取到的群名称/人数/接收设置等，落在这里供面板显示。
-- code/detail 一并存，于是"上次为什么没取到"在重新打开面板时仍然可见。
CREATE TABLE IF NOT EXISTS group_meta (
    group_ref       TEXT PRIMARY KEY,
    name            TEXT NOT NULL DEFAULT '',
    member_num      INTEGER NOT NULL DEFAULT 0,
    finger_memo     TEXT NOT NULL DEFAULT '',
    class_text      TEXT NOT NULL DEFAULT '',
    tags            TEXT NOT NULL DEFAULT '',
    recv_msg_setting TEXT NOT NULL DEFAULT '',
    member_role     TEXT NOT NULL DEFAULT '',
    allow_proactive INTEGER NOT NULL DEFAULT 0,
    joined_at       TEXT NOT NULL DEFAULT '',
    code            TEXT NOT NULL DEFAULT '',
    detail          TEXT NOT NULL DEFAULT '',
    updated_at      REAL NOT NULL DEFAULT 0
);

-- 动作执行证据（2026-10-13 安全审计）：每次处置动作执行后如实落一条。
-- 与 violations 是「执行」与「判定」两本账，成功与失败都写 —— 只记成功等于把失败藏起来。
-- 读写逻辑见 :mod:`infra.storage_actions`（ActionEvidenceMixin）。
-- ⚠️ 老库补表靠下面这条 ``CREATE TABLE IF NOT EXISTS`` —— ``executescript(_SCHEMA)``
-- 在每次 ``initialize()`` 都跑一遍，因此**不需要**在 ``_migrate()`` 里再补一遍。
-- （表是新建的，不存在"给已有表补列"那种只有升级才暴露的缺陷。）
CREATE TABLE IF NOT EXISTS action_evidence (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           REAL    NOT NULL,
    group_ref    TEXT    NOT NULL DEFAULT '',
    sender_ref   TEXT    NOT NULL DEFAULT '',
    message_id   TEXT    NOT NULL DEFAULT '',
    action       TEXT    NOT NULL DEFAULT '',
    ok           INTEGER NOT NULL DEFAULT 0,
    --: ok / skipped / failed：跳过不是失败，总览与证据页都按它分类。
    status       TEXT    NOT NULL DEFAULT '',
    code         TEXT    NOT NULL DEFAULT '',
    detail       TEXT    NOT NULL DEFAULT '',
    mute_seconds INTEGER NOT NULL DEFAULT 0,
    dry_run      INTEGER NOT NULL DEFAULT 0
);
-- 索引理由：读路径（面板）恒为"按群筛选 + 最近优先"，故走 (group_ref, id) 复合索引。
-- id 单调递增，等价于写入顺序 —— 同一秒内的多条动作结果也能稳定倒序。
CREATE INDEX IF NOT EXISTS idx_action_evidence_group ON action_evidence (group_ref, id);
-- 证据页按 message_id 关联违规/原始记录。
CREATE INDEX IF NOT EXISTS idx_action_evidence_message ON action_evidence (message_id);
--: v0.73.2 性能修复：证据页按 (group_ref,message_id) 批量关联原始消息/违规记录。
--: v0.70.0 的逐行相关子查询没有这些索引：violations 会全表扫描，
--: raw_messages 会按群扫全部消息；表一大就拖住整个 SQLite 连接/锁。
CREATE INDEX IF NOT EXISTS idx_action_evidence_ts ON action_evidence (ts);
-- 管理操作审计只保存窄字段和小型结构化结果，消息正文由原始 / 出站记录单独管理。
CREATE TABLE IF NOT EXISTS admin_audit (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           REAL    NOT NULL,
    finished_at  REAL    NOT NULL DEFAULT 0,
    source       TEXT    NOT NULL DEFAULT '',
    action_key   TEXT    NOT NULL DEFAULT '',
    group_ref    TEXT    NOT NULL DEFAULT '',
    actor_ref    TEXT    NOT NULL DEFAULT '',
    actor_name   TEXT    NOT NULL DEFAULT '',
    actor_role   TEXT    NOT NULL DEFAULT '',
    message_id   TEXT    NOT NULL DEFAULT '',
    status       TEXT    NOT NULL DEFAULT 'started',
    result_code  TEXT    NOT NULL DEFAULT '',
    reply_code   TEXT    NOT NULL DEFAULT '',
    duration_ms  INTEGER NOT NULL DEFAULT 0,
    details      TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_admin_audit_time_id
    ON admin_audit (ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_admin_audit_group_time
    ON admin_audit (group_ref, ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_admin_audit_action_time
    ON admin_audit (action_key, ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_admin_audit_source_time
    ON admin_audit (source, ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_admin_audit_actor_time
    ON admin_audit (actor_ref, ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_admin_audit_started_time
    ON admin_audit (ts, id) WHERE status = 'started';
CREATE INDEX IF NOT EXISTS idx_violations_msg
    ON violations (group_ref, message_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_raw_messages_msg
    ON raw_messages (group_ref, message_id, id DESC);

-- 新词表系统（v0.64.0）：词表成为**可以自己建的实体**（多表 + 逐表后果/生效群）。
-- 旧表 ``word_lists`` 保留不删（回退用）；读写与迁移见 :mod:`infra.storage_wordlists`。
-- 三张表由每次 ``initialize()`` 的 ``CREATE TABLE IF NOT EXISTS`` 覆盖老库，
-- 而"把旧词条搬进来"是**数据迁移**，在 ``_migrate()`` 里显式做（幂等）。
CREATE TABLE IF NOT EXISTS word_list_defs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL UNIQUE,
    enabled       INTEGER NOT NULL DEFAULT 1,
    recall        INTEGER NOT NULL DEFAULT 0,
    notify        INTEGER NOT NULL DEFAULT 0,
    mute          INTEGER NOT NULL DEFAULT 0,
    mute_seconds  INTEGER NOT NULL DEFAULT 600,
    severity      INTEGER NOT NULL DEFAULT 10,
    global_scope  INTEGER NOT NULL DEFAULT 1,
    builtin       INTEGER NOT NULL DEFAULT 0,
    created_at    REAL    NOT NULL,
    updated_at    REAL    NOT NULL,
    --: 警告按表勾选，文案沿用本群的群内警告文案。
    --: 群内文案复用群策略里的「群内警告文案」—— ``{category}`` 对词表命中就是
    --: 「命中词表「<表名>」」（由 core/rules/wordlist.py 填），表名自动出现；
    --: **命中词（hits）一个字都不进群内文本**（用户 2026-10-04 立的规，见 core/actions/warn.py）。
    warn          INTEGER NOT NULL DEFAULT 0,
    --: ★ v0.66.7（用户要求）：**匹配档位下放到每张表**。
    --: ``-1`` = 跟随全局默认（``advanced.wordlist_match_level``）——
    --: 这是刻意的默认值：老库补列后**行为与升级前一模一样**，
    --: 想单独调的表再在面板里选。
    match_level   INTEGER NOT NULL DEFAULT -1,
    --: ★ v0.71.0：这张文字词表是否参与「图片中的文字」本地 OCR 匹配。
    --: 0 = 不参与（默认，升级后行为不变）；只对文字词表生效，
    --: 图片黑名单表（image_list_defs）不加这个开关。
    ocr_image_text INTEGER NOT NULL DEFAULT 0,
    --: 内置检测器类型。普通可编辑词表为 keyword，内置身份证明细检测为 id_card_18。
    detector_type TEXT NOT NULL DEFAULT 'keyword'
);

CREATE TABLE IF NOT EXISTS word_list_targets (
    list_id    INTEGER NOT NULL,
    group_ref  TEXT    NOT NULL,
    PRIMARY KEY (list_id, group_ref)
);

CREATE TABLE IF NOT EXISTS word_list_entries (
    list_id    INTEGER NOT NULL,
    word       TEXT    NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    source     TEXT    NOT NULL DEFAULT 'manual',
    created_at REAL    NOT NULL,
    PRIMARY KEY (list_id, word)
);

-- 图片黑名单的分表模型（v0.68.0）：与上面词表三表**同名同义**，
-- 前端/后端可以共用渲染逻辑。读写见 :mod:`infra.storage_imagelists`。
-- 旧的 ``image_blacklist``（单表 + scope）**保留不删**（回退用），
-- 数据由 ``migrate_image_lists_v1`` 一次性搬过来（幂等、失败不影响启动）。
CREATE TABLE IF NOT EXISTS image_list_defs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL UNIQUE,
    enabled       INTEGER NOT NULL DEFAULT 1,
    recall        INTEGER NOT NULL DEFAULT 1,
    notify        INTEGER NOT NULL DEFAULT 0,
    warn          INTEGER NOT NULL DEFAULT 0,
    mute          INTEGER NOT NULL DEFAULT 0,
    mute_seconds  INTEGER NOT NULL DEFAULT 600,
    severity      INTEGER NOT NULL DEFAULT 10,
    global_scope  INTEGER NOT NULL DEFAULT 1,
    builtin       INTEGER NOT NULL DEFAULT 0,
    --: 仅 builtin 的「某群默认表」填群标识；'' = 全局表 / 自定义表。
    group_owner   TEXT    NOT NULL DEFAULT '',
    --: 感知哈希阈值。**v0.68.0 起必须是具体数字，不再有 -1**：
    --: -1 = 「跟随全局」那种间接层在这里不成立（它跟的是本群策略，而本群策略
    --: 里那一项在设置页看不见、在新群默认模板里也藏得很深）⇒ 用户看到的值
    --: 与实际生效值对不上。现在**看到什么就是什么**，老库里的 -1 由
    --: ``migrate_image_lists_v2`` 统一落成 16。
    phash_max_distance INTEGER NOT NULL DEFAULT 16,
    created_at    REAL    NOT NULL,
    updated_at    REAL    NOT NULL,
    --: 这张表**是否参与感知哈希比对**（0/1）。精确哈希轨不受它影响
    --: （精确轨恒开：同一份字节没有误杀风险）。
    --:
    --: ⚠️ 放在**最末尾**：老库靠 ``ALTER TABLE ADD COLUMN`` 追加，新列只可能
    --: 落在末尾 ⇒ 只有写在这里，全新库与升级库的物理列序才**完全一致**
    --: （本项目踩过"三处列序不一致 ⇒ 整行错位、值串到隔壁字段"）。
    phash_enable  INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS image_list_targets (
    list_id    INTEGER NOT NULL,
    group_ref  TEXT    NOT NULL,
    PRIMARY KEY (list_id, group_ref)
);

CREATE TABLE IF NOT EXISTS image_list_items (
    list_id    INTEGER NOT NULL,
    hash       TEXT    NOT NULL,
    phash      TEXT    NOT NULL DEFAULT '',
    note       TEXT    NOT NULL DEFAULT '',
    source     TEXT    NOT NULL DEFAULT 'manual',
    source_ref TEXT    NOT NULL DEFAULT '',
    created_at REAL    NOT NULL,
    --: 同一张图可以同时存在于**多张表**（不同后果），所以唯一键是 (表, 哈希)。
    PRIMARY KEY (list_id, hash)
);
-- 仅索引有感知指纹的条目。精确匹配直接使用表的复合主键。
CREATE INDEX IF NOT EXISTS idx_image_items_phash_recent
    ON image_list_items(list_id, created_at DESC) WHERE phash <> '';
-- 分批扫描使用 (created_at, hash) 做稳定游标；旧索引保留供统计/旧版本兼容。
CREATE INDEX IF NOT EXISTS idx_image_items_phash_scan
    ON image_list_items(list_id, created_at DESC, hash DESC) WHERE phash <> '';
-- 断网补偿判定队列（2026-10-17）：断网期间模型判不了的消息**不丢**，网络恢复后补判。
--
-- 为什么快照必须**自包含**（存文本 / 上下文条目 / 词表命中 / 原始结构，不只存外键）：
-- ``raw_messages`` 有保留期与条数上限，而补判可能发生在清理之后。那时按
-- message_id 回查只会查到空 —— 空上下文会让连带撤回**永久丢失**，且返回
-- ``skipped/「无需」``（"无需"口径、不报错），事后查不出任何线索。
--
-- 为什么 ``UNIQUE`` 是这三个列：与 :mod:`infra.event_dedup` 同一口径
-- （``platform_id`` + 平台消息标识 —— 平台会重复推送同一条消息），
-- 再加上 ``group_ref``，因为本表要按群读取、且同一 message_id 在不同群必须能
-- 被分别处置。
--
-- ⚠️ 老库补表靠下面这条 ``CREATE TABLE IF NOT EXISTS`` —— ``executescript(_SCHEMA)``
-- 在每次 ``initialize()`` 都跑一遍，因此**不需要**在 ``_migrate()`` 里再补一遍。
-- 读写逻辑见 :mod:`infra.storage_backfill`（BackfillMixin）。
CREATE TABLE IF NOT EXISTS judge_backfill (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    created_ts       REAL    NOT NULL,
    -- pending / judging / done / dropped / unknown（取值全集见 storage_backfill.STATES）
    state            TEXT    NOT NULL DEFAULT 'pending',
    -- 领走时 +1（**动手之前**落库）⇒ 上限策略与"试了几次"可查。
    attempts         INTEGER NOT NULL DEFAULT 0,
    -- 下次最早什么时候可以被领走（epoch 秒）。等待中的行会被推后而不是丢弃。
    next_try_at      REAL    NOT NULL DEFAULT 0,
    platform         TEXT    NOT NULL DEFAULT '',
    platform_id      TEXT    NOT NULL DEFAULT '',
    group_ref        TEXT    NOT NULL DEFAULT '',
    message_id       TEXT    NOT NULL DEFAULT '',
    sender_ref       TEXT    NOT NULL DEFAULT '',
    sender_name      TEXT    NOT NULL DEFAULT '',
    -- 消息**发生**的时刻（不是入队时刻）—— 补判时按它算 age_seconds，
    -- 但**不得**据此在本地拦下撤回（平台窗口经实测不成立，见 core/ports.py）。
    message_ts       REAL    NOT NULL DEFAULT 0,
    text             TEXT    NOT NULL DEFAULT '',
    image_urls       TEXT    NOT NULL DEFAULT '[]',
    context_entries  TEXT    NOT NULL DEFAULT '[]',
    wl_hits          TEXT    NOT NULL DEFAULT '[]',
    raw_payload      TEXT    NOT NULL DEFAULT '',
    raw_rendered     TEXT    NOT NULL DEFAULT '',
    judge_reason     TEXT    NOT NULL DEFAULT '',
    last_error       TEXT    NOT NULL DEFAULT '',
    reserved_actions TEXT    NOT NULL DEFAULT '',
    UNIQUE (platform_id, group_ref, message_id)
);
-- 索引理由：领取恒为"挑最旧的一条 pending 且已到点"，故走 (state, next_try_at, id)。
CREATE INDEX IF NOT EXISTS idx_judge_backfill_take
    ON judge_backfill (state, next_try_at, id);
-- 判定留痕（2026-10-18）：**每次**调用判定模型记一行，供「原始记录」页点开查看。
-- 为什么单独一张表：一条消息可能被调多次（重试 / 降级 / 补判）⇒ 1:N；
-- 而 raw_archive 阶段在 judge **之前**跑，往那一行补写要 UPDATE + 回传行号，更脆弱。
CREATE TABLE IF NOT EXISTS judge_calls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL    NOT NULL,
    call_ts         REAL    NOT NULL DEFAULT 0,
    platform        TEXT    NOT NULL DEFAULT '',
    platform_id     TEXT    NOT NULL DEFAULT '',
    group_ref       TEXT    NOT NULL DEFAULT '',
    message_id      TEXT    NOT NULL DEFAULT '',
    message_ts      REAL    NOT NULL DEFAULT 0,
    --: live = 当场判的；backfill = 补判的。
    source          TEXT    NOT NULL DEFAULT 'live',
    ok              INTEGER NOT NULL DEFAULT 0,
    --: 失败原因码（ok 时为空；timeout / error / network_down / not_configured / llm_skipped…）。
    --: ⚠️ 「没判」必须能一眼看出来，不许与「判为合规」混同。
    reason          TEXT    NOT NULL DEFAULT '',
    provider_id     TEXT    NOT NULL DEFAULT '',
    used_provider_id TEXT   NOT NULL DEFAULT '',
    latency_ms      INTEGER NOT NULL DEFAULT 0,
    --: 原文**截断前**的长度 —— 界面上要如实告诉用户"被砍了、原文有多长"。
    reply_chars     INTEGER NOT NULL DEFAULT 0,
    reply           TEXT    NOT NULL DEFAULT '',
    reply_truncated INTEGER NOT NULL DEFAULT 0,
    parsed_ok       INTEGER NOT NULL DEFAULT 0,
    violation       INTEGER NOT NULL DEFAULT 0,
    severity        INTEGER NOT NULL DEFAULT 0,
    category        TEXT    NOT NULL DEFAULT '',
    judge_reason    TEXT    NOT NULL DEFAULT '',
    image_count     INTEGER NOT NULL DEFAULT 0
);
-- 索引理由：读路径恒为"按 message_id 取这条消息的全部留痕"（K1 精确关联）。
CREATE INDEX IF NOT EXISTS idx_judge_calls_msg
    ON judge_calls (message_id, platform_id, group_ref);
-- 索引理由：保留期清理按 ts 扫。
CREATE INDEX IF NOT EXISTS idx_judge_calls_ts ON judge_calls (ts);
-- 短路补写的那一条**每消息只能有一行**（重投/重跑不许堆重复行）。
-- 用**部分唯一索引**：只约束 source='short_circuit'，不影响 live 的多候选记录。
CREATE UNIQUE INDEX IF NOT EXISTS idx_judge_calls_short_circuit
    ON judge_calls (platform_id, group_ref, message_id)
    WHERE source = 'short_circuit';

--: ★ v0.67.0：**每群管理员名单**（用户 2026-10-20 要求「管理员按群隔离」）。
--: 为什么不复用 group_policies：那张表"有没有一行"就是"这个群归不归机器人管"的判据
--: （infra/grouppolicy.py 的 is_configured ⇒ 分发门的 group_not_configured）。
--: 为了加个管理员而往那里写一行，会**顺带把审核打开** —— 这条副作用是硬伤。
CREATE TABLE IF NOT EXISTS group_admins (
    group_ref   TEXT NOT NULL,
    sender_ref  TEXT NOT NULL,
    added_at    REAL NOT NULL DEFAULT 0,
    added_by    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (group_ref, sender_ref)
);
CREATE INDEX IF NOT EXISTS idx_group_admins_group ON group_admins (group_ref);

--: ★ v0.67.0：**入群申请**（人工审批；绝不自动批）。
--: UNIQUE(group_ref, join_request_id) 有两个作用：重复拉取不堆重复行；
--: 并且是"只批一次"的落点（status 的条件更新 = 那张票，见 infra/storage_join.py）。
CREATE TABLE IF NOT EXISTS join_requests (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    group_ref       TEXT NOT NULL,
    join_request_id TEXT NOT NULL,
    member_ref      TEXT NOT NULL DEFAULT '',
    username        TEXT NOT NULL DEFAULT '',
    apply_at        REAL NOT NULL DEFAULT 0,
    apply_source    TEXT NOT NULL DEFAULT '',
    invited_by      TEXT NOT NULL DEFAULT '',
    risk_tips       TEXT NOT NULL DEFAULT '',
    verify_text     TEXT NOT NULL DEFAULT '',
    --: pending / processing / approved / declined / failed
    status          TEXT NOT NULL DEFAULT 'pending',
    result_code     TEXT NOT NULL DEFAULT '',
    result_detail   TEXT NOT NULL DEFAULT '',
    decided_at      REAL NOT NULL DEFAULT 0,
    decided_from    TEXT NOT NULL DEFAULT '',
    seen_at         REAL NOT NULL DEFAULT 0,
    raw             TEXT NOT NULL DEFAULT '',
    --: ★★ v0.67.1：**稳定去重键** = ``成员|申请时刻``（见 core/join_request_key.py）。
    --: 为什么必须要它（真机缺陷 2026-10-20）：平台返回的 ``join_request_id``
    --: **每次拉取都会变**（同一条申请连续拉 5 次 → 5 个不同的 160 字符值），
    --: 拿它做唯一键 ⇒ 每点一次「从平台刷新」就多一行（实测 9 行里 2 组重复）。
    --: ⚠️ 位置刻意放在**最后**：``ALTER TABLE ADD COLUMN`` 只能追加到末尾，
    --: 这样"全新安装"与"从旧库升级"的列序**完全一致**（同 raw_messages.recalled_at）。
    dedup_key       TEXT NOT NULL DEFAULT ''
);
--: ⚠️ **旧索引 ``idx_join_requests_uniq``（group_ref, join_request_id）在 v0.67.1 被弃用**：
--: 那个键不稳定（平台令牌每次拉取都变），留着只会让人以为"幂等有了"。
--: ⚠️ 新的唯一索引 ``idx_join_requests_dedup`` **刻意不在这里建** ——
--: 老库此刻还没有 ``dedup_key`` 列，`CREATE INDEX ... (group_ref, dedup_key)`
--: 会当场 ``no such column`` ⇒ **整个 initialize() 失败、store 变 not ready**
--: （实测：老库升级后列表直接变空，正因为建索引在建列之前）。
--: 它由 :func:`infra.storage_join.migrate_join_requests_v2` 在「补完列 + 合并完重复行」
--: **之后**建立 —— 那里才是唯一能保证顺序的地方。
CREATE INDEX IF NOT EXISTS idx_join_requests_status
    ON join_requests (group_ref, status, apply_at);

--: OCR 结果（v0.71.0）：每张图片一条，供盘查“这张图识别出了什么/命中哪张表”。
--: 用户明确要求 OCR 文本入库；保留期不单独设，跟 raw_messages 一样由
--: ``advanced.storage_retention_days`` 决定，维护清理时写 deletion_audit。
CREATE TABLE IF NOT EXISTS ocr_results (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL    NOT NULL,
    group_ref       TEXT    NOT NULL DEFAULT '',
    sender_ref      TEXT    NOT NULL DEFAULT '',
    platform        TEXT    NOT NULL DEFAULT '',
    message_id      TEXT    NOT NULL DEFAULT '',
    image_index     INTEGER NOT NULL DEFAULT 0,
    image_sha256    TEXT    NOT NULL DEFAULT '',
    engine          TEXT    NOT NULL DEFAULT '',
    engine_version  TEXT    NOT NULL DEFAULT '',
    profile         TEXT    NOT NULL DEFAULT '',
    status          TEXT    NOT NULL DEFAULT '',
    text            TEXT    NOT NULL DEFAULT '',
    char_count      INTEGER NOT NULL DEFAULT 0,
    confidence      REAL,
    elapsed_ms      INTEGER NOT NULL DEFAULT 0,
    matched_list_ids TEXT   NOT NULL DEFAULT '[]',
    detail          TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ocr_results_ts ON ocr_results (ts);
CREATE INDEX IF NOT EXISTS idx_ocr_results_message
    ON ocr_results (message_id, image_index);

--: 自定义正则规则组（与文字词表、图片黑名单并列的独立内容黑名单能力）。
CREATE TABLE IF NOT EXISTS regex_list_defs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL UNIQUE,
    enabled         INTEGER NOT NULL DEFAULT 1,
    recall          INTEGER NOT NULL DEFAULT 0,
    warn            INTEGER NOT NULL DEFAULT 0,
    notify          INTEGER NOT NULL DEFAULT 0,
    mute            INTEGER NOT NULL DEFAULT 0,
    mute_seconds    INTEGER NOT NULL DEFAULT 600,
    severity        INTEGER NOT NULL DEFAULT 10,
    global_scope    INTEGER NOT NULL DEFAULT 1,
    ocr_image_text  INTEGER NOT NULL DEFAULT 0,
    created_at      REAL    NOT NULL,
    updated_at      REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS regex_list_targets (
    list_id   INTEGER NOT NULL,
    group_ref TEXT    NOT NULL,
    PRIMARY KEY (list_id, group_ref)
);
CREATE TABLE IF NOT EXISTS regex_rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id    INTEGER NOT NULL,
    pattern    TEXT    NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    source     TEXT    NOT NULL DEFAULT 'manual',
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL,
    UNIQUE (list_id, pattern)
);
CREATE INDEX IF NOT EXISTS idx_regex_rules_list ON regex_rules (list_id, id);
CREATE INDEX IF NOT EXISTS idx_regex_targets_group ON regex_list_targets (group_ref, list_id);

--: 系统内置规则的代码在 core/builtin_rules.py；这里只保存用户配置。
CREATE TABLE IF NOT EXISTS builtin_rule_configs (
    rule_key       TEXT PRIMARY KEY,
    enabled        INTEGER NOT NULL DEFAULT 0,
    recall         INTEGER NOT NULL DEFAULT 0,
    warn           INTEGER NOT NULL DEFAULT 0,
    notify         INTEGER NOT NULL DEFAULT 0,
    mute           INTEGER NOT NULL DEFAULT 0,
    mute_seconds   INTEGER NOT NULL DEFAULT 600,
    severity       INTEGER NOT NULL DEFAULT 10,
    global_scope   INTEGER NOT NULL DEFAULT 0,
    created_at     REAL    NOT NULL,
    updated_at     REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS builtin_rule_targets (
    rule_key  TEXT NOT NULL,
    group_ref TEXT NOT NULL,
    PRIMARY KEY (rule_key, group_ref)
);
CREATE INDEX IF NOT EXISTS idx_builtin_targets_group
    ON builtin_rule_targets (group_ref, rule_key);
--: 删除审计（2026-11-02）：批量删除/清理动作的唯一落点。
--: 用户库曾出现 raw 在 01:09 被截断、维护日志全是 0；旧的写入裁剪路径
--: 不写日志，无法定责。本表记录所有批量删除的来源/对象/范围/删除数/前后量/说明。
CREATE TABLE IF NOT EXISTS deletion_audit (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           REAL    NOT NULL,
    source       TEXT    NOT NULL DEFAULT '',
    target       TEXT    NOT NULL DEFAULT '',
    scope        TEXT    NOT NULL DEFAULT '',
    removed      INTEGER NOT NULL DEFAULT 0,
    before_count INTEGER,
    after_count  INTEGER,
    group_ref    TEXT    NOT NULL DEFAULT '',
    detail       TEXT    NOT NULL DEFAULT '',
    --: 聚合键：同一来源/对象/范围/日期的重复删除合并成一行（避免逐条裁剪把审计表撑爆）。
    event_key    TEXT    NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_deletion_audit_event_key
    ON deletion_audit (event_key) WHERE event_key <> '';
CREATE INDEX IF NOT EXISTS idx_deletion_audit_ts ON deletion_audit (ts);
"""

#: ⚠️ 词表种类常量**只在这里 import 一次**（第 42 行那段），**不要在本文件里
#: 再赋值一份**。2026-10-13 实测踩到：这里原先又写了一份
#: ``WORD_KIND_BLACKLIST/SENSITIVE/WORD_KINDS``（注释还写着"这里再导出"，
#: 但代码是**重新赋值**）——**后定义者赢** ⇒ 从 ``infra.storage``
#: import 到的 `WORD_KINDS` 是那份**过期的两元素元组**，而新增的
#: ``danger`` 种类在 `infra.storage_words` 里明明有、从这里看却是"不存在"。
#: 表现会是：谁照约定从 `infra.storage` 取种类清单，谁就**静默**看不到新词表。
#: 单一来源：常量定义在 :mod:`infra.storage_words`，本文件只转出。


class SqliteStore(
    ActionEvidenceMixin,
    AdminAuditMixin,
    DeletionAuditMixin,
    GroupAdminMixin,
    JoinRequestMixin,
    BackfillMixin,
    JudgeCallMixin,
    OverviewStatsMixin,
    ImageHashMixin,
    #: ★ v0.68.0：图片黑名单的**分表**模型（defs / targets / items）。
    #: 旧的 ``ImageHashMixin``（单表 + scope）**保留**：老库的数据与回退都靠它。
    ImageListMixin,
    GroupPolicyMixin,
    GroupBindingMixin,
    GroupBindingPlatformMixin,
    WordListMixin,
    WordListDefMixin,
    RegexListMixin,
    BuiltinRuleMixin,
    OcrResultMixin,
    PluginSettingsMixin,
    UserAssetMixin,
    GroupMetaMixin,
    RawMessageMixin,
    GroupMemberMixin,
    DedupCacheMixin,
):
    """违规记录存储。实现 :class:`core.ports.StorePort`。

    数据按域拆成几个 mixin（图片哈希 / 分群策略 / 群绑定 / 词表），
    各自一个文件 —— 这张宿主只留"连接、锁、schema、违规记录"。
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        retention_days: int = 90,
        text_len: int = 200,
    ) -> None:
        self._path = Path(db_path)
        self._retention_days = max(1, int(retention_days))
        self._text_len = max(0, int(text_len))
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._ready = False

    def set_retention_days(self, days: int) -> None:
        """用**DB 设置合并后的值**刷新保留期。

        为什么需要它：``store`` 在功能装配阶段构造，早于
        ``_load_plugin_settings()`` 把面板 DB 设置合并进 ``Settings``；
        如果只在构造时读一次，数据库里的 ``storage_retention_days``
        会永远被 AstrBot 配置页/默认 90 覆盖 —— 维护任务会按错误的
        天数删除原始记录/违规记录。启动加载完成后由 services feature
        调本方法同步。
        """
        self._retention_days = max(1, int(days))

    # -- 生命周期 -----------------------------------------------------------

    async def initialize(self) -> bool:
        """建库建表。返回是否成功；失败只记日志，不影响插件启动。"""
        try:
            await asyncio.to_thread(self._connect)
        except Exception as exc:
            _log.warning("[N-Guard] 持久化初始化失败（将降级为不落盘）：%s", exc)
            return False
        self._ready = True
        return True

    def _connect(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path), check_same_thread=False, timeout=10.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            _migrate(conn)
            initialize_pagination_stats(conn)
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            finally:
                conn.close()
            raise
        self._conn = conn

    async def close(self) -> None:
        conn = self._conn
        if conn is None:
            return
        try:
            await asyncio.to_thread(self._close_connection, conn)
        except Exception as exc:
            _log.debug("[N-Guard] 关闭数据库时出错（已忽略）：%s", exc)

    def _close_connection(self, conn: sqlite3.Connection) -> None:
        """Serialize close with SQLite work already running in worker threads."""
        with self._lock:
            if self._conn is not conn:
                return
            try:
                conn.close()
            finally:
                self._conn = None
                self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready and self._conn is not None

    # -- 写入 ---------------------------------------------------------------

    async def add_violation(
        self,
        *,
        envelope: MessageEnvelope,
        severity: int,
        category: str,
        reason: str,
        rule_names: Sequence[str],
        dry_run: bool,
        timestamp: float,
    ) -> bool:
        """写入一条违规记录。

        Returns:
            ``True`` = **确实**写进去了；``False`` = 没写成（存储未就绪 / 写入失败）。

        **为什么必须返回这个布尔值**（本项目的纪律：禁止假成功）：

        旧实现返回 ``None``，且存储未就绪时**静默 return**。调用方
        （``RecordStage``）看不到任何区别，于是流水线会认为"已经记下了" ——
        而实际上什么都没写。后果是**递增禁言永远不会升级**，
        而且没有任何日志能解释为什么。

        这就是"提示成功但实际没做"。因此现在：**写操作必须报告是否真的改变了数据**。
        """
        if not self.ready:
            return False
        row = (
            float(timestamp),
            envelope.platform,
            envelope.platform_id,
            envelope.group_ref,
            envelope.sender_ref,
            envelope.sender_name,
            envelope.message_id,
            int(severity),
            str(category),
            str(reason),
            ",".join(str(r) for r in rule_names),
            envelope.text[: self._text_len] if self._text_len else "",
            1 if dry_run else 0,
        )
        try:
            await asyncio.to_thread(self._insert, row)
        except Exception as exc:
            # 落盘失败必须留痕，否则"记录功能坏了"会完全不可见
            _log.warning("[N-Guard] 写入违规记录失败：%s", exc)
            return False
        return True

    async def add_violation_once(
        self,
        *,
        envelope: MessageEnvelope,
        severity: int,
        category: str,
        reason: str,
        rule_names: Sequence[str],
        dry_run: bool,
        timestamp: float,
    ) -> dict[str, Any]:
        """写入举报判定结果；同一群同一消息只保留一条同类型记录。

        群成员举报不会改变原消息本身。重复举报或自动审核已经记录过的消息时，
        不应重复增加违规次数。这里用共享连接锁包住“查重 + 插入”，避免并发
        举报在两次请求之间同时通过查重。返回结构化结果而不是静默布尔值。
        """
        if not self.ready:
            return {"stored": False, "duplicate": False, "reason": "not_ready"}
        message_id = str(getattr(envelope, "message_id", "") or "").strip()
        if not message_id:
            stored = await self.add_violation(
                envelope=envelope,
                severity=severity,
                category=category,
                reason=reason,
                rule_names=rule_names,
                dry_run=dry_run,
                timestamp=timestamp,
            )
            return {
                "stored": bool(stored),
                "duplicate": False,
                "reason": "" if stored else "write_failed",
            }
        row = (
            float(timestamp),
            envelope.platform,
            envelope.platform_id,
            envelope.group_ref,
            envelope.sender_ref,
            envelope.sender_name,
            message_id,
            int(severity),
            str(category),
            str(reason),
            ",".join(str(r) for r in rule_names),
            envelope.text[: self._text_len] if self._text_len else "",
            1 if dry_run else 0,
        )
        try:
            return await asyncio.to_thread(
                self._insert_violation_once,
                row,
                str(envelope.platform_id or ""),
                str(envelope.group_ref or ""),
                message_id,
                1 if dry_run else 0,
            )
        except Exception as exc:
            _log.warning("[N-Guard] 写入举报违规记录失败：%s", exc)
            return {"stored": False, "duplicate": False, "reason": "write_failed"}

    def _insert_violation_once(
        self,
        row: tuple,
        platform_id: str,
        group_ref: str,
        message_id: str,
        dry_run: int,
    ) -> dict[str, Any]:
        assert self._conn is not None
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM violations"
                " WHERE platform_id = ? AND group_ref = ? AND message_id = ?"
                " AND dry_run = ? LIMIT 1",
                (platform_id, group_ref, message_id, dry_run),
            ).fetchone()
            if existing is not None:
                return {"stored": False, "duplicate": True, "reason": "duplicate"}
            self._conn.execute(
                "INSERT INTO violations (ts, platform, platform_id, group_ref,"
                " sender_ref, sender_name, message_id, severity, category, reason,"
                " rules, text, dry_run) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            self._conn.commit()
        return {"stored": True, "duplicate": False, "reason": ""}

    def _insert(self, row: tuple) -> None:
        assert self._conn is not None
        with self._lock:
            self._conn.execute(
                "INSERT INTO violations (ts, platform, platform_id, group_ref,"
                " sender_ref, sender_name, message_id, severity, category, reason,"
                " rules, text, dry_run) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            self._conn.commit()

    # -- 查询 ---------------------------------------------------------------

    async def count_violations(
        self, *, group_ref: str, sender_ref: str, since: float
    ) -> int:
        """统计时间窗内的**真实**违规次数（不含演练记录）。"""
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(
                self._count, str(group_ref), str(sender_ref), float(since)
            )
        except Exception as exc:
            _log.warning("[N-Guard] 查询违规计数失败：%s", exc)
            return 0

    def _count(self, group_ref: str, sender_ref: str, since: float) -> int:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "SELECT COUNT(*) FROM violations WHERE group_ref=? AND sender_ref=?"
                " AND ts>=? AND dry_run=0",
                (group_ref, sender_ref, since),
            )
            row = cursor.fetchone()
        return int(row[0]) if row else 0

    #: 违规记录的列顺序 —— 读取时按它 zip 成 dict，**只有这一处定义**。
    #: 抽出来是因为 ``_recent`` 与 ``list_violations`` 共用同一批列：
    #: 抄两份必然漂移，而漂移的后果是"某个字段永远是 None"且不报错。
    _VIOLATION_COLS = (
        "id", "ts", "group_ref", "sender_ref", "sender_name", "severity", "category",
        "reason", "rules", "text", "dry_run",
        #: 2026-10-23（v0.68.3）：面板要在展开行里显示**平台原始 JSON**
        #: （里面有图片链接等，用户靠它去核对/找图）。关联键只能是
        #: ``(group_ref, message_id)`` —— **绝不按时间猜**（把 A 消息的原始数据
        #: 挂到 B 头上，比不显示更糟）。老库里 ``message_id`` 可能是空串，
        #: 那时就如实显示"没有对应的原始记录"。
        "message_id",
    )

    @staticmethod
    def _violation_where(
        group_ref: str,
        since: float | None,
        until: float | None,
        query: str,
        snapshot_id: int | None = None,
    ) -> tuple[str, tuple]:
        """拼违规记录的 WHERE 子句。**全参数绑定**，无拼接注入面。"""
        clauses: list[str] = []
        params: list[Any] = []
        if group_ref is not None and not isinstance(group_ref, str):
            raise ValueError("group_ref 必须是文本")
        group = str(group_ref or "").strip()
        if len(group) > 512:
            raise ValueError("group_ref 超过允许长度")
        if group:
            clauses.append("group_ref = ?")
            params.append(group)
        if since is not None and not isinstance(since, bool):
            since_value = float(since)
            if not math.isfinite(since_value):
                raise ValueError("since 必须是有限时间戳")
            clauses.append("ts >= ?")
            params.append(since_value)
        elif since is not None:
            raise ValueError("since 不能是布尔值")
        if until is not None and not isinstance(until, bool):
            until_value = float(until)
            if not math.isfinite(until_value):
                raise ValueError("until 必须是有限时间戳")
            clauses.append("ts <= ?")
            params.append(until_value)
        elif until is not None:
            raise ValueError("until 不能是布尔值")
        if since is not None and until is not None and since_value > until_value:
            raise ValueError("开始时间不能晚于结束时间")
        if snapshot_id is not None:
            if isinstance(snapshot_id, bool) or not isinstance(snapshot_id, int):
                raise ValueError("snapshot_id 必须是整数")
            if snapshot_id < 0 or snapshot_id > 9_223_372_036_854_775_807:
                raise ValueError("snapshot_id 超出 SQLite 整数范围")
            clauses.append("id <= ?")
            params.append(snapshot_id)
        if query is not None and not isinstance(query, str):
            raise ValueError("query 必须是文本")
        token = str(query or "").strip()
        if len(token) > 256:
            raise ValueError("query 超过允许长度")
        if token:
            # 面板上"找那条骂人的"最常见的用法是搜说明或发送者昵称
            clauses.append("(reason LIKE ? OR sender_name LIKE ? OR category LIKE ?)")
            like = f"%{token}%"
            params.extend([like, like, like])
        sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return sql, tuple(params)

    async def recent(self, *, limit: int = 50, group_ref: str = "") -> list[dict[str, Any]]:
        """最近的违规记录（供面板展示）。"""
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._recent, int(limit), str(group_ref))
        except Exception as exc:
            _log.warning("[N-Guard] 查询违规记录失败：%s", exc)
            return []

    def _recent(self, limit: int, group_ref: str) -> list[dict[str, Any]]:
        assert self._conn is not None
        sql = (
            f"SELECT {', '.join(self._VIOLATION_COLS)} FROM violations"
            " ORDER BY id DESC LIMIT ?"
        )
        params: tuple = ()
        if group_ref:
            sql = (
                f"SELECT {', '.join(self._VIOLATION_COLS)} FROM violations"
                " WHERE group_ref=? ORDER BY id DESC LIMIT ?"
            )
            params = (group_ref,)
        with self._lock:
            cursor = self._conn.execute(sql, (*params, max(1, min(limit, 1000))))
            rows = cursor.fetchall()
        out = [dict(zip(self._VIOLATION_COLS, row)) for row in rows]
        #: 与 :meth:`_list_violations` **同一套** raw_id 反查 ——
        #: 降级路径（老存储层）也要能在展开行里看平台原始数据，
        #: 否则同一个功能在两条路径上表现不同（本项目最恨的"两处各算一遍"）。
        self._attach_raw_ids(out)
        return out

    async def list_violations_page(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        group_ref: str = "",
        since: float | None = None,
        until: float | None = None,
        query: str = "",
        snapshot_id: int | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
        known_count: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """**分页**读违规记录（面板用）。

        为什么必须分页而不是只给 ``recent(limit)``
        -------------------------------------------------
        2026-10-05 用户问：「违规记录你做了分页查看吗？如果没做的话会不会太长
        导致加载失败？」——查证结果是：**不会加载失败**（面板只要 50 条、
        存储层还有 1000 条上限），但**只能看到最新的那一屏**，
        第 51 条以前的记录在界面上没有任何入口。这是真实缺口，不是理论风险。

        SQL 筛选与行读取只取有限条数。计数和群筛选清单由独立面板接口读取，
        不能让慢统计阻塞首屏列表。存储入口再次钳制参数，避免绕过 Web 路由时
        提交负数、极大偏移或超长关键词。
        """
        if not self.ready:
            return {"rows": [], "snapshot_id": None, "error": "storage_not_ready"}
        try:
            page_limit = self._bounded_violation_integer(limit, 50, 1, 200)
            page_offset = self._bounded_violation_integer(offset, 0, 0, 9_007_199_254_740_991)
            if snapshot_id is not None:
                snapshot_id = self._normalize_violation_snapshot(snapshot_id)
            if before_id is not None:
                before_id = self._normalize_violation_snapshot(before_id)
                if before_id == 0:
                    raise ValueError("before_id 必须是正整数")
            if after_id is not None:
                after_id = self._normalize_violation_snapshot(after_id)
                if after_id == 0:
                    raise ValueError("after_id 必须是正整数")
            if known_count is not None:
                known_count = self._normalize_violation_snapshot(known_count)
                if known_count > 9_007_199_254_740_991:
                    raise ValueError("known_count 超出浏览器精确整数范围")
            if before_id is not None and after_id is not None:
                raise ValueError("before_id 与 after_id 不能同时提供")
            if (before_id is not None or after_id is not None) and page_offset:
                raise ValueError("游标翻页不能同时使用 offset")
            rows, effective_snapshot, has_older, has_newer = await asyncio.to_thread(
                self._list_violations, page_limit, page_offset,
                group_ref, since, until, query,
                snapshot_id, before_id, after_id, known_count, cancel_event,
            )
            return {
                "rows": rows, "snapshot_id": effective_snapshot,
                "has_older": has_older, "has_newer": has_newer,
            }
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 分页读取违规记录失败：%s", type(exc).__name__)
            return {"rows": [], "snapshot_id": None, "error": type(exc).__name__}

    async def list_violations(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        group_ref: str = "",
        since: float | None = None,
        until: float | None = None,
        query: str = "",
        snapshot_id: int | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
        known_count: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """兼容旧调用方的列表接口；新面板优先用 ``list_violations_page``。"""
        page = await self.list_violations_page(
            limit=limit, offset=offset, group_ref=group_ref, since=since, until=until,
            query=query, snapshot_id=snapshot_id, before_id=before_id,
            after_id=after_id, known_count=known_count, cancel_event=cancel_event,
        )
        return list(page.get("rows") or [])

    def _list_violations(
        self, limit: int, offset: int, group_ref: str,
        since: float | None, until: float | None, query: str,
        snapshot_id: int | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
        known_count: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[dict[str, Any]], int, bool, bool]:
        assert self._conn is not None
        if before_id is not None and after_id is not None:
            raise ValueError("before_id 与 after_id 不能同时提供")
        # 使用独立只读连接，不占用审核写入共用的 SQLite 连接锁。
        with read_connection(self, cancel_event=cancel_event) as conn:
            conn.execute("BEGIN")
            try:
                if snapshot_id is None:
                    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM violations").fetchone()
                    snapshot_id = int(row[0] or 0) if row else 0
                where, params = self._violation_where(
                    group_ref, since, until, query, snapshot_id=snapshot_id
                )
                if before_id is not None:
                    if before_id > snapshot_id:
                        raise ValueError("before_id 超过当前分页快照")
                    cursor_where = where + (" AND " if where else " WHERE ") + "id < ?"
                    fetched = conn.execute(
                        f"SELECT {', '.join(self._VIOLATION_COLS)} FROM violations{cursor_where}"
                        " ORDER BY id DESC LIMIT ?",
                        params + (before_id, limit + 1),
                    ).fetchall()
                    has_older = len(fetched) > limit
                    rows = fetched[:limit]
                    has_newer = bool(rows)
                elif after_id is not None:
                    if after_id > snapshot_id:
                        raise ValueError("after_id 超过当前分页快照")
                    cursor_where = where + (" AND " if where else " WHERE ") + "id > ?"
                    fetched = conn.execute(
                        f"SELECT {', '.join(self._VIOLATION_COLS)} FROM violations{cursor_where}"
                        " ORDER BY id ASC LIMIT ?",
                        params + (after_id, limit + 1),
                    ).fetchall()
                    has_newer = len(fetched) > limit
                    rows = list(reversed(fetched[:limit]))
                    has_older = bool(rows)
                # 任意页用窄主键定位，再读有限宽行，避免 OFFSET 直接跳过大正文列。
                elif offset > 0:
                    total = None
                    # 浏览器提交的总量不可信。服务端在同一快照重算，
                    # 同时让超出末页的巨大 offset 在扫描记录索引前结束。
                    total = exact_page_count(
                        self, conn, table="violations", where=where, params=params,
                        group_ref=group_ref, snapshot_id=snapshot_id,
                        unfiltered=since is None and until is None and not query,
                        cancel_event=cancel_event,
                    )
                    use_ascending = total is not None and offset > total // 2
                    take = min(limit, max(0, total - offset)) if use_ascending else limit + 1
                    start = max(0, total - offset - take) if use_ascending else offset
                    direction = "ASC" if use_ascending else "DESC"
                    anchor = None
                    if take > 0:
                        anchor = conn.execute(
                            f"SELECT id FROM violations{where} ORDER BY id {direction} LIMIT 1 OFFSET ?",
                            params + (start,),
                        ).fetchone()
                    if anchor is None:
                        rows = []
                    else:
                        anchor_id = int(anchor[0])
                        comparison = ">=" if use_ascending else "<="
                        anchored_where = where + (" AND " if where else " WHERE ") + f"id {comparison} ?"
                        rows = conn.execute(
                            f"SELECT {', '.join(self._VIOLATION_COLS)} FROM violations{anchored_where}"
                            f" ORDER BY id {direction} LIMIT ?",
                            params + (anchor_id, take),
                        ).fetchall()
                    if use_ascending:
                        rows = list(reversed(rows))
                    has_older = (offset + min(len(rows), limit) < total) if total is not None else len(rows) > limit
                    rows = rows[:limit]
                    has_newer = bool(rows)
                else:
                    rows = conn.execute(
                        f"SELECT {', '.join(self._VIOLATION_COLS)} FROM violations{where}"
                        " ORDER BY id DESC LIMIT ?",
                        params + (limit + 1,),
                    ).fetchall()
                    has_older = len(rows) > limit
                    rows = rows[:limit]
                    has_newer = False
                out = [dict(zip(self._VIOLATION_COLS, row)) for row in rows]
                self._attach_raw_ids(out, connection=conn, cancel_event=cancel_event)
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
        return out, snapshot_id, has_older, has_newer

    @staticmethod
    def _normalize_violation_snapshot(value: Any) -> int:
        """校验来自网页的ID快照，拒绝 bool、浮点和超出 SQLite 整数的值。"""
        if isinstance(value, bool):
            raise ValueError("snapshot_id 不能是布尔值")
        token = str(value).strip()
        if not token or not token.isascii() or not token.isdecimal():
            raise ValueError("snapshot_id 必须是十进制非负整数")
        result = int(token)
        if result > 9_223_372_036_854_775_807:
            raise ValueError("snapshot_id 超出 SQLite 整数范围")
        return result

    @staticmethod
    def _bounded_violation_integer(
        value: Any, default: int, minimum: int, maximum: int
    ) -> int:
        """严格解析分页整数，拒绝 bool、浮点和非十进制输入后再钳界。"""
        if isinstance(value, bool):
            raise ValueError("分页值不能是布尔值")
        if isinstance(value, int):
            number = value
        elif isinstance(value, str):
            token = value.strip()
            sign = 1
            if token.startswith(("+", "-")):
                sign = -1 if token[0] == "-" else 1
                token = token[1:]
            if not token or not token.isascii() or not token.isdecimal():
                raise ValueError("分页值必须是十进制整数")
            significant = token.lstrip("0") or "0"
            # 避免对任意长网页参数调用 int()。
            if len(significant) > 18:
                number = maximum + 1 if sign > 0 else minimum - 1
            else:
                number = sign * int(significant)
        elif value is None:
            number = default
        else:
            raise ValueError("分页值必须是整数")
        return max(minimum, min(maximum, number))

    async def current_violation_snapshot(
        self, *, cancel_event: threading.Event | None = None
    ) -> int | None:
        """取得当前最大违规记录ID，作为多次分页请求共用的新增记录边界。"""
        if not self.ready:
            return None
        try:
            return await asyncio.to_thread(self._current_violation_snapshot, cancel_event)
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 读取违规记录快照失败：%s", type(exc).__name__)
            return None

    def _current_violation_snapshot(
        self, cancel_event: threading.Event | None = None
    ) -> int:
        with read_connection(self, cancel_event=cancel_event) as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM violations").fetchone()
            return int(row[0] or 0) if row else 0

    def _attach_raw_ids(
        self,
        rows: list[dict[str, Any]],
        *,
        connection: sqlite3.Connection | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """给每行补一个 ``raw_id``（原始记录表里的主键），供面板展开时取平台原始 JSON。

        为什么**批量一次查**而不是每行查一次：一页 50 行 ⇒ 50 次查询，
        而且都在 ``_lock`` 里；一次 ``IN (...)`` 就够。

        关联键 = ``(group_ref, message_id)`` + ``direction='in'``：
        * **不按时间猜** —— 这是本项目反复强调的：把 A 消息的原始数据挂到 B 头上，
          比"不显示"更糟；
        * 同一条消息可能有多行原始记录（重投/补判）⇒ 取 ``id`` 最大的那条（最新）。
        * 老库 / 演练记录 ``message_id`` 为空 ⇒ 不参与查询，``raw_id`` 留 ``None``，
          面板如实说"没有对应的原始记录"。
        """
        pairs = sorted({
            (str(r.get("group_ref") or ""), str(r.get("message_id") or "").strip())
            for r in rows
            if str(r.get("group_ref") or "")
            and str(r.get("message_id") or "").strip()
        })
        if not pairs:
            for row in rows:
                row["raw_id"] = None
            return
        # 按完整的 (群, 消息 ID) 配对查，避免跨群重号带来误关联。
        wanted = " UNION ALL ".join("SELECT ? AS group_ref, ? AS message_id" for _ in pairs)
        pair_params = tuple(value for pair in pairs for value in pair)
        lookup_sql = (
            "SELECT r.id, r.group_ref, r.message_id FROM raw_messages r"
            f" JOIN ({wanted}) AS wanted"
            " ON r.group_ref=wanted.group_ref AND r.message_id=wanted.message_id"
            " WHERE r.direction='in' ORDER BY r.id"
        )
        own_connection = connection is None
        manager = read_connection(self, cancel_event=cancel_event) if own_connection else None
        try:
            if manager is None:
                conn = connection
                found = conn.execute(
                    lookup_sql, pair_params,
                ).fetchall()
            else:
                with manager as conn:
                    found = conn.execute(
                        lookup_sql, pair_params,
                    ).fetchall()
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:  # 老库没有 raw_messages？不阻断列表
            _log.warning(
                "[N-Guard] 反查原始记录失败（展开时看不到平台原始数据）：%s",
                type(exc).__name__,
            )
            for row in rows:
                row["raw_id"] = None
            return
        best: dict[tuple[str, str], int] = {}
        for rid, gref, mid in found:
            key = (str(gref or ""), str(mid or ""))
            #: ORDER BY id ⇒ 后写覆盖前写 = 取最新那条。
            best[key] = int(rid)
        for row in rows:
            key = (str(row.get("group_ref") or ""), str(row.get("message_id") or ""))
            row["raw_id"] = best.get(key)

    async def count_violations_filtered(
        self,
        *,
        group_ref: str = "",
        since: float | None = None,
        until: float | None = None,
        query: str = "",
        dry_run: bool | None = None,
        snapshot_id: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> int | None:
        """按筛选条件计数（面板分页要显示"共 N 条"）。

        ⚠️ **名字必须是这个，不能叫 ``count_violations``**。
        后者是 :class:`core.ports.StorePort` 声明的契约方法
        （按 ``group_ref + sender_ref + since`` 统计某成员的违规次数，
        供"累计违规 → 禁言升级"用，见 ``core.pipeline._strike_count``）。

        2026-10-05 踩过一次：本方法一开始就叫 ``count_violations``，
        于是**在类体里把端口契约方法覆盖掉了**（同名后定义者赢）。
        ``_strike_count`` 的调用随即抛 ``TypeError``，而那里有
        ``except Exception: return 1`` —— 异常被吞，表现为
        **累计违规次数永远是 1、禁言升级永不触发**，且没有任何报错。
        ``tests`` 之外的守卫见 ``_raw_archive_2026-10-05/e2e_raw_panel.py``
        里的"同名方法覆盖"静态检查。
        """
        if not self.ready:
            return None
        try:
            if dry_run is not None and not isinstance(dry_run, bool):
                raise ValueError("dry_run 必须是布尔值或 None")
            if snapshot_id is not None:
                snapshot_id = self._normalize_violation_snapshot(snapshot_id)
            return await asyncio.to_thread(
                self._count_violations_filtered, group_ref, since, until,
                query, dry_run, snapshot_id, cancel_event,
            )
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 统计违规记录失败：%s", type(exc).__name__)
            return None

    def _count_violations_filtered(
        self, group_ref: str, since: float | None, until: float | None,
        query: str, dry_run: bool | None = None,
        snapshot_id: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> int:
        assert self._conn is not None
        where, params = self._violation_where(
            group_ref, since, until, query, snapshot_id=snapshot_id
        )
        extra: list[str] = []
        if dry_run is True:
            extra.append("dry_run = 1")
        elif dry_run is False:
            extra.append("dry_run = 0")
        if extra:
            joiner = " AND " if where else " WHERE "
            where = where + joiner + " AND ".join(extra)
        with read_snapshot(self, cancel_event=cancel_event) as conn:
            return exact_page_count(
                self, conn, table="violations", where=where, params=params,
                group_ref=group_ref, snapshot_id=snapshot_id,
                unfiltered=since is None and until is None and not query and dry_run is None,
                cancel_event=cancel_event,
            )

    async def violation_groups(
        self, *, cancel_event: threading.Event | None = None
    ) -> list[dict[str, Any]]:
        """哪些群有违规记录（面板筛选下拉用），附条数与最近时间。"""
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._violation_groups, cancel_event)
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 列出违规记录的群失败：%s", type(exc).__name__)
            return []

    def _violation_groups(
        self, cancel_event: threading.Event | None = None
    ) -> list[dict[str, Any]]:
        assert self._conn is not None
        with read_connection(self, cancel_event=cancel_event) as conn:
            rows = conn.execute(
                "SELECT group_ref, COUNT(*), MAX(ts) FROM violations"
                " GROUP BY group_ref ORDER BY MAX(ts) DESC LIMIT 500"
            ).fetchall()
        return [
            {"group_ref": r[0], "count": int(r[1]), "last_ts": r[2]} for r in rows
        ]

    # -- 维护 ---------------------------------------------------------------

    async def purge_older_than(self, cutoff: float) -> int:
        """清理过期记录，返回删除行数。"""
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._purge, float(cutoff))
        except Exception as exc:
            _log.warning("[N-Guard] 清理过期记录失败：%s", exc)
            return 0

    def _purge(self, cutoff: float) -> int:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute("DELETE FROM violations WHERE ts < ?", (cutoff,))
            self._conn.commit()
            return int(cursor.rowcount or 0)

    async def purge_by_retention(self) -> int:
        """按配置的保留天数清理。

        ⚠️ 判定留痕（`judge_calls`）**一并清**：它存的是模型返回原文，
        属于同一条保留期承诺；漏掉它 = 界面上删了、库里还留着。
        """
        cutoff = time.time() - self._retention_days * 86400.0
        removed = await self.purge_older_than(cutoff)
        removed += await self.purge_judge_calls(before=cutoff)
        return removed

    async def purge_violations(
        self,
        *,
        all: bool = False,
        before: float | None = None,
        group_ref: str = "",
    ) -> int:
        """删除违规记录，返回删除条数。**默认什么都不删**。

        三种范围（**必须显式指定其一**）：

        * ``all=True`` —— 清空整张表。这是最危险的一档，所以它**没有默认值**，
          调用方必须把 ``all=True`` 写出来。设计意图很直接：
          "不小心清库"不该由打错一个参数造成，而应由一次**明确的**声明造成。
        * ``before=<时间戳>`` —— 清该时间之前的（保留期清理走这条）；
        * ``group_ref=<群标识>`` —— 只清某个群的。

        一个都没给 → **返回 0 且什么都不做**，并记一条日志。
        这比"没给参数就全清"安全得多：前者是"没干活"，后者是"库没了"。

        ⚠️ 本方法**不碰** ``raw_messages`` —— 原始消息与违规记录是两类数据，
        面板上也是两个独立的清除按钮。混在一起会让"我只想清违规记录"的人
        顺手把聊天原文也删了。
        """
        if not self.ready:
            return 0
        if not all and before is None and not group_ref:
            # 安全默认：不带范围就什么都不删。**必须留痕**，
            # 否则调用方会以为"清过了"（返回 0 也可能是"本来就没有"）。
            _log.warning(
                "[N-Guard] 拒绝清理违规记录：未指定范围"
                "（需要 all=True / before=时间戳 / group_ref=群标识 之一）"
            )
            return 0
        try:
            return await asyncio.to_thread(
                self._purge_violations, bool(all), before, str(group_ref or "")
            )
        except Exception as exc:
            _log.warning("[N-Guard] 清理违规记录失败：%s", exc)
            return 0

    def _purge_violations(self, all_records: bool, before: float | None, group_ref: str) -> int:
        assert self._conn is not None
        clauses: list[str] = []
        params: list[Any] = []
        if before is not None:
            clauses.append("ts < ?")
            params.append(float(before))
        if group_ref:
            clauses.append("group_ref = ?")
            params.append(group_ref)
        if all_records and not clauses:
            # 全清：不加 WHERE。走到这里说明调用方**显式**要了 all=True。
            sql = "DELETE FROM violations"
        else:
            sql = "DELETE FROM violations WHERE " + " AND ".join(clauses)
        with self._lock:
            cursor = self._conn.execute(sql, tuple(params))
            removed = int(cursor.rowcount or 0)
            self._conn.commit()
        return removed

    # -- kv 版本号（宿主能力，所有 mixin 共用）-------------------------------
    #
    # 每个数据域都有自己的版本号（词表 / 分群策略 / 群绑定 / 图片哈希），
    # 任何一次写入 +1，供内存侧判断"要不要重建缓存/自动机"。
    # 这两个方法是**宿主**的责任 —— 各个 mixin 只声明它们存在。

    def _read_kv_int(self, key: str) -> int:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,))
            row = cursor.fetchone()
        try:
            return int(row[0]) if row else 0
        except (TypeError, ValueError):
            return 0

    def _bump_kv(self, conn: sqlite3.Connection, key: str) -> None:
        """把某个 kv 计数 +1。供各个 mixin 调用。"""
        _bump_kv_impl(conn, key)

# ---------------------------------------------------------------------------
# 模块级工具
# ---------------------------------------------------------------------------


def _bump_kv_impl(conn: sqlite3.Connection, key: str) -> None:
    """把某个 kv 计数 +1。**调用方必须已持有锁**（这里刻意不加锁避免自死锁）。"""
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, '1')"
        " ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)",
        (key,),
    )


# ---------------------------------------------------------------------------
# 结构迁移（后加的列）
# ---------------------------------------------------------------------------


def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column: str, declaration: str
) -> bool:
    """幂等地给已有表补一列。**确实新增了才返回 True**（不谎报）。

    ``table`` / ``column`` / ``declaration`` 全是代码里的字面量常量，
    不含任何用户输入，因此这里的 f-string 拼接不构成注入面。
    """
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    if column in existing:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
    _log.info("[N-Guard] 存储迁移：已给 %s 补上列 %s", table, column)
    return True


def _migrate(conn: sqlite3.Connection) -> None:
    """给**已有库**补上后加的列，并做一次性**数据/配置值**迁移。

    为什么必须单独做这一步：``CREATE TABLE IF NOT EXISTS`` 在表已存在时
    **整条建表语句被跳过** —— 新加的列永远不会出现在老库里，随后任何
    ``SELECT platform_id`` 都会直接报 ``no such column``。这类缺陷只在
    "从旧版本升级"时暴露，全新安装永远测不出来，所以迁移必须显式、幂等。

    数据迁移（新表是 `CREATE TABLE IF NOT EXISTS` 就会建）走各自的模块函数，
    每个自带幂等标记 —— 配置值 :func:`migrate_settings_defaults`、
    词表 :func:`migrate_wordlists_v2`。
    """
    _add_column_if_missing(
        conn, "group_bindings", "platform_id", "TEXT NOT NULL DEFAULT ''"
    )
    #: 成员画像保留最新消息证据的资料/角色，老记录没有该事实。
    #: 老库补空值与 0，保留其原有昵称、角色和计数，不伪造回填时间。
    _add_column_if_missing(
        conn, "group_members", "member_nickname", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "group_members", "sender_avatar", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "group_members", "profile_observed_at", "REAL NOT NULL DEFAULT 0"
    )
    _add_column_if_missing(
        conn, "group_members", "profile_source", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "group_members", "role_observed_at", "REAL NOT NULL DEFAULT 0"
    )
    _add_column_if_missing(
        conn, "group_members", "role_source", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "group_members", "profile_message_at", "REAL NOT NULL DEFAULT 0"
    )
    _add_column_if_missing(
        conn, "group_members", "role_message_at", "REAL NOT NULL DEFAULT 0"
    )
    #: v0.70.0：动作证据增加 status（ok/skipped/failed）。老库先补空列，
    #: 再按旧 ok + code 回填 —— 这样历史“跳过”不会被继续展示成失败。
    _add_column_if_missing(
        conn, "action_evidence", "status", "TEXT NOT NULL DEFAULT ''"
    )
    conn.execute(
        "UPDATE action_evidence SET status = CASE"
        " WHEN ok = 1 THEN 'ok'"
        " WHEN code IN ('skipped', 'suppressed_recent', 'dry_run', 'disabled', 'not_enabled')"
        " THEN 'skipped'"
        " ELSE 'failed' END"
        " WHERE status = ''"
    )
    #: v0.66.7：词表**匹配档位下放到每张表**。老库补 `-1` = 跟随全局默认，
    #: 于是"升级即变行为"这件事**不会发生** —— 想单独调的表才去面板里选。
    #: （``-1`` 而不是 ``3``：写死 3 会让"以后改全局默认"对老表全部失效，
    #: 而那正是本项目踩过的"改了默认值、已部署实例没生效"。）
    _add_column_if_missing(
        conn, "word_list_defs", "match_level", "INTEGER NOT NULL DEFAULT -1"
    )
    # 感知哈希列（v0.36.0）：老库里的黑名单条目补成空串 = "没有感知指纹"，
    # 于是这些条目仍按精确前缀匹配工作 —— **不会因为升级而失效**。
    _add_column_if_missing(
        conn, "image_blacklist", "phash", "TEXT NOT NULL DEFAULT ''"
    )
    # 来源群列：老黑名单条目没有这条信息 ⇒ 补成空串 =「不知道来自哪个群」，
    # 这是**事实**（那时根本没存过），不是"丢失"。
    # 只加列、不动数据；补了会打一行 info 日志（可见）。
    # ⚠️ 没有这一步，老库上任何 `SELECT ... source_ref` 都会
    # ``no such column`` ⇒ 图片黑名单列表整页打不开（新装永远测不出来）。
    _add_column_if_missing(
        conn, "image_blacklist", "source_ref", "TEXT NOT NULL DEFAULT ''"
    )
    # 可引用 ID（v0.45.0）：老库里已有的记录补成空串 =「这条没有可引用 ID」。
    # 于是面板对它们如实显示"没有"并提供替代入口，**不谎报、也不假装能引用**。
    # ⚠️ 没有这一步，从 v0.44.0 升上来的库会在 `SELECT ... quote_ref` 上直接报
    # ``no such column`` —— 而那会让整个「原始记录」页打不开（新装永远测不出来）。
    _add_column_if_missing(
        conn, "raw_messages", "quote_ref", "TEXT NOT NULL DEFAULT ''"
    )
    #: 有效消息时间索引在 schema/migration 完成后创建，因此更老的 raw 表缺该列时
    #: 会先安全补列，避免 executescript 在旧表上提前因建索引失败。
    _add_column_if_missing(
        conn, "raw_messages", "message_ts", "REAL NOT NULL DEFAULT 0"
    )
    #: 方向列（v0.46.1）：老库里的历史记录**全是机器人收到的**，
    #: 默认 'in' 正好就是它们的事实 —— 于是升级后统计口径不变。
    _add_column_if_missing(
        conn, "raw_messages", "direction", "TEXT NOT NULL DEFAULT 'in'"
    )
    #: 撤回留痕列（v0.62.3）：默认 ``0`` = "没撤回成功过" —— 对老库里的每一行
    #: 都是**事实**（那时还没有按正文反查，也就不存在"撤过还被匹配到"的问题）。
    #: ⚠️ 缺这一步的后果不是报错，而是**更难发现的那种**：老库里
    #: ``SELECT ... recalled_at`` 直接 ``no such column`` ⇒「按正文反查」整条路
    #: 抛异常被上层吞成"零命中" ⇒ 用户看到"没匹配到"，而**记录明明在**。
    #: （全新安装永远测不出来 —— 这就是"迁移四件套"里"真造一个缺列旧库来测"的意义。）
    _add_column_if_missing(
        conn, "raw_messages", "recalled_at", "REAL NOT NULL DEFAULT 0"
    )
    #: 词表「群内通知」后果列（v0.64.0 实现期，2026-10-13）：默认 ``0`` = "没勾" ——
    #: 对旧库里每一行都是**事实**（那时还没有这个后果），升级后行为不变。
    #: ⚠️ 缺这一步的后果不是报错，而是**更难发现的那种**：老库里 ``SELECT d.warn``
    #: 直接 ``no such column`` ⇒ 读词表定义/取群生效词表整条路抛异常被上层吞成
    #: "空清单" ⇒ 用户看到"词表不生效"，而**表明明在**（`list_defs` 返回空列表）。
    #: ⇒ 这正是"迁移四件套"里"真造一个缺列旧库来测"的意义（全新安装永远测不出来）。
    _add_column_if_missing(
        conn, "word_list_defs", "warn", "INTEGER NOT NULL DEFAULT 0"
    )
    #: v0.71.0：文字词表「识别图片中的文字」开关。老库补 0 = 不参与，
    #: 升级后行为不变；只有用户显式勾选的表才走 OCR。
    _add_column_if_missing(
        conn, "word_list_defs", "ocr_image_text", "INTEGER NOT NULL DEFAULT 0"
    )
    _add_column_if_missing(
        conn, "word_list_defs", "detector_type", "TEXT NOT NULL DEFAULT 'keyword'"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_word_list_detector_type"
        " ON word_list_defs(detector_type)"
        " WHERE detector_type <> '' AND detector_type <> 'keyword'"
    )
    # 一次性**配置值**迁移：把存量里仍是旧默认的行抬到新默认。
    # 这里能改"值"而不只是"列"，是因为它跑在 ``CREATE TABLE`` **之后** ——
    # ``plugin_settings`` / ``kv`` 两表此时必定已存在；且调用点位于
    # ``_load_plugin_settings`` **之前**（见 features/services_feature.py 的
    # on_startup 顺序），所以抬高的值会被随后的"读库"看到、当场生效。
    migrate_settings_defaults(conn)
    migrate_moderation_actions(conn)
    # 新词表系统（v0.64.0）：把旧 ``word_lists`` 词条搬进新三表 + 建内置表。
    # **幂等**（用 kv 标记），且**失败不影响启动** —— 旧表原样保留，回退无碍。
    # 这一步只在"已经有旧数据"的库里做事；全新库只是建出三份内置空表。
    migrate_wordlists_v2(conn)
    # 先把早期位于文字词表中的身份证配置迁出，再补齐当前代码注册的新规则默认值。
    migrate_builtin_rules_from_wordlist(conn)
    ensure_builtin_configs(conn)
    # 旧全局正则三项设置一次性迁入独立的「自定义正则」。
    migrate_legacy_regex_settings(conn)
    #: ★★ v0.67.1：入群申请**去重键换血**（真机缺陷 2026-10-20）。
    #: 平台返回的 ``join_request_id`` 每次拉取都会变 ⇒ 旧唯一键形同虚设 ⇒
    #: 用户每点一次「从平台刷新」就多一行（现场 9 行里 2 组重复）。
    #: 这一步：补 ``dedup_key`` 列 → 回填 → **合并已堆出来的重复行** → 换唯一索引。
    #: **幂等**（kv 标记）；只在"老库"上有活干，全新库建表就是新结构。
    migrate_join_requests_v2(conn)
    #: ★ v0.68.0：图片黑名单从「单表 + scope」换成三表（用户要求分表/分群/分表动作）。
    #: 旧 ``image_blacklist`` 的行按 scope 搬进「全局拉黑」/「群内拉黑 · 群」，
    #: **旧表原样保留**（回退用）。幂等（kv 标记）；失败只记 warning，不影响启动。
    migrate_image_lists_v1(conn)
    #: 每张图片表**自己的**感知哈希开关（v0.68.0，2026-10-22 用户拍板）：
    #: 「跟随全局」这个语义在这里不成立（它跟的是分群策略，而那一项在设置页
    #: 看不见）⇒ 阈值一律落成具体数字，开关下放到表。
    #: 默认 ``1``：老表在升级前"有指纹就比"，补 1 才是**行为不变**。
    _add_column_if_missing(
        conn, "image_list_defs", "phash_enable", "INTEGER NOT NULL DEFAULT 1"
    )
    #: 必须在**补列之后**：它要写 ``phash_enable`` 之外还要读它、并建群唯一索引。
    #: ⚠️ 顺序反了会在老库上直接抛 ``no such column``（新装永远测不出来）。
    migrate_image_lists_v2(conn)
    # 旧设置键清理 + 旧值迁移：必须排在图片/词表/正则迁移之后。
    migrate_removed_settings(conn)
    # 必须在补 message_ts 后建表达式索引。表达式与 storage_raw._where 保持一致。
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_messages_effective_time "
        "ON raw_messages (COALESCE(NULLIF(message_ts, 0), ts))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_messages_group_effective_time "
        "ON raw_messages (group_ref, COALESCE(NULLIF(message_ts, 0), ts))"
    )
    # 必须在补 quote_ref 之后创建：从更老版本升级时，CREATE TABLE IF NOT EXISTS
    # 不会给旧 raw_messages 加列，提前建索引会让整库初始化失败。
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_messages_group_quote "
        "ON raw_messages (group_ref, quote_ref, id DESC) WHERE quote_ref <> ''"
    )


