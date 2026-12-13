# astrbot_plugin_profanity_censor

OneBot 11 消息采集 → 本地粗筛 → AI 两轮识别 → **按现有 JSON 结构**写入桌面词库。

针对「一周 AI 消耗 ≤10 元、硬上限 20 元」做了专门设计，实测在中等活跃群里
**每周花费通常在 0.5~3 元**。

---

## 1. 它做什么

| 步骤 | 说明 |
|---|---|
| ① 采集 | 监听消息（默认 OneBot 11，可配置任意平台），按天写入 `messages/YYYY-MM-DD.jsonl` |
| ② 粗筛 | 每天定时把当日消息用**本地词库**扫描，只保留疑似片段 |
| ③ 第一轮 AI | 疑似片段按编号批量送给 AI，去掉误报（输出只有编号，极省 token） |
| ④ 第二轮 AI | 只对确认的候选词做 severity 分级（输出 `{"词":等级}` 单行 JSON） |
| ⑤ 落盘 | 按目标文件**现有字段与顺序**追加新词，写入前备份，写后校验 |

> **平台无关**：采集层只依赖 `event.message_str`（消息文本），不依赖适配器特殊能力。
> 默认只采集 `aiocqhttp`，把 `platform_scope` 设为 `all` 即可采集
> QQ 官方、Telegram、Discord 等任意能提供文本的平台。

---

## 2. 成本控制机制（重要）

省 token 不是靠少调用，而是靠**信息量**：

1. **本地先筛**：一天几百上千条消息，粗筛后通常只剩几十个片段。正常闲聊一个字都不发。
2. **第一轮只回编号**：模型只需输出 `{"n":[3,7,9]}`，不知道原文也能判，输出 token 极少。
3. **第二轮只回等级**：`{"傻逼":2,"滚蛋":1}`，一条一两百字。
4. **限制输出长度**：两轮都设了 `max_tokens`，模型没有空间长篇解释。
5. **片段去重合并**：同一句话里的多个脏话合成一段，不重复发送。
6. **敏感内容不外发**：涉政/涉黄/暴力类（severe 级）**只本地判定，永不发送给 AI**。
   含 severe 词的整条消息原文也不会外发。
7. **硬性止损**：
   - 滚动 7 天花费 ≥ `weekly_budget`（默认 10 元）→ 自动降级纯本地模式；
   - 滚动 7 天花费 ≥ `weekly_budget_hard`（默认 20 元）→ 强制停止 AI 调用；
   - `max_ai_calls_per_run`（默认 8 次）→ 单次分析调用上限，防止异常数据刷爆。

**实测参考**：单次分析通常 2~4 次 AI 调用、数千 input token、数百 output token，
按 DeepSeek 价格约 **0.001~0.01 元/天**，一周在 0.1~0.5 元量级。

### 价格配置说明

> **本插件默认使用 DeepSeek API 进行预估。如果需要用其他模型，请自行查询官方价格，或者让 AI 帮你改。**

已内置的默认单价（单位：元 / 千 token）：

| 配置项 | 默认值 | 对应官方价 |
|---|---|---|
| `price_per_1k_input` | `0.002` | 输入 2 元/百万（缓存未命中，**高峰时段**价） |
| `price_per_1k_output` | `0.008` | 输出 8 元/百万（**高峰时段**价） |

说明：

- 模型为 `deepseek-flash`，即 **DeepSeek-V4.1-Flash-1017**，价格页：[DeepSeek 模型 & 价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)
- DeepSeek 分时段计价：北京时间工作日 9:00-12:00、14:00-18:00 为**高峰**，其余时间（含周末、节假日）为**空闲，价格减半**（输入 1 元/百万、输出 4 元/百万）。
- 本插件默认在凌晨 03:30 分析，属于空闲时段。但这里仍按**高峰价**填写，属于**保守估算**：
  真实花费只会比统计值更低，因此 `weekly_budget` / `weekly_budget_hard` 的止损阈值不会被低估突破。
- 若你在白天手动执行 `/脏话 分析`，按高峰价估算同样准确。
- 更换模型时请同步修改这两项，否则统计与止损阈值都会算偏（不影响 DeepSeek 侧的真实扣费）。

---

## 3. 安装

把整个 `astrbot_plugin_profanity_censor` 目录放到：

```
<AstrBot>/data/plugins/astrbot_plugin_profanity_censor/
```

然后重启 AstrBot（或在 WebUI 插件页重新加载）。**无需任何第三方依赖**。

---

## 4. 关键配置

在 WebUI → 插件 → 脏话巡查 → 配置 中填写：

| 配置项 | 默认 | 说明 |
|---|---|---|
| `output_json_path` | `~/Desktop/SensitiveLexicon.json` | 目标文件。`~/Desktop` 会自动解析真实桌面（含 OneDrive 重定向） |
| `provider_id` | `deepseek/deepseek-flash` | 两轮识别用模型，**建议用便宜的** |
| `analysis_time` | `03:30` | 每天几点分析。凌晨跑能保证「前一天」数据完整 |
| `analysis_target_day` | `yesterday` | 分析昨天（推荐）还是今天 |
| `json_write_mode` | `merge` | **保持 merge**：只追加新词，原内容一字不动 |
| `platform_scope` | `onebot` | `onebot` 只管 OneBot 11；`all` 采集任意平台 |
| `group_whitelist` / `private_whitelist` | 空 | 限定采集范围，减少无关数据 |
| `dry_run` | `false` | 首次部署建议先开一次，确认效果后再关 |

### 关于 JSON 结构

插件会**自动识别**目标文件结构并原地写入，支持：

```jsonc
{"lastUpdateDate": "2025/12/18", "words": ["福音会", "法轮功", ...]}   // 你桌面的现有格式
{"words": {"词": null}}       // 字典形式
["词1", "词2"]                 // 根数组
{"meta": {...}, "foo": [...]}  // 自动识别到唯一的字符串数组字段
```

保护措施：
- 原有字段、字段顺序、词条顺序**完全保留**；
- 已有词不会重复写入；
- 文件不是合法 JSON → **拒绝写入**，不会破坏原文件；
- 找到不到可识别数组字段 → 中止并报错，而不是乱加字段；
- 每次写入前自动备份到同目录 `.bak/`。

---

## 5. 指令（管理员，私聊使用）

| 指令 | 作用 |
|---|---|
| `/脏话 状态` | 查看今日采集量、预算、结果路径 |
| `/脏话 分析` | 立即分析昨天 |
| `/脏话 分析 2026-12-12` | 立即分析指定日期 |
| `/脏话 测试` | 用样例消息自检本地词库（不调用 AI） |

AstrBot 全局管理员可用；也可在 `admin_qq` 里填 QQ 号放行。

---

## 6. 数据目录

```
data/plugin_data/astrbot_plugin_profanity_censor/
├── messages/2026-12-13.jsonl   # 原始消息（只留最近 keep_days 天）
├── reports/2026-12-13.json     # 每日分析报告
└── cost.json                   # 滚动 7 天花费
```

---

## 7. 调参建议

- **花费偏高**：降低 `max_snippets`（每天送 AI 的片段上限），或调低 `round1_max_snippets`、`round2_max_terms`。
- **漏检多**：在 `extra_words` 里补词，或降低 `min_message_length`。
- **误报多**：在 `whitelist_words` 里加豁免词（如「日更」「干货」）。
- **想完全免费**：开 `local_only`，只用本地词库判定，歧义词不写入。
- **机器经常关机**：`max_catchup_days` 会在启动后补跑漏掉的日期。

---

## 8. 自测

```bash
# 纯离线（不需要 AstrBot、不需要网络）
python tests/test_offline.py
```

覆盖：词库匹配与变形、AI 输出解析、成本拦截、两轮流程、severe 不外发、
JSON 结构保持与回滚、消息存储、端到端、路径解析，共 84 项断言。
