# 极限施压式优化审计（v1.6.0）

> 方法：数量级目标 + 防作弊红线 + 可执行验证器 + 收敛边界。
> 原版金句（100x faster / delete half / formally prove）一律不直接采用，
> 只保留其逼出架构级思考的内核，补上基线、等价性边界与机器验证手段。
> 本文档是审计记录；执行时必须遵守的契约在 `SKILL.md` 的「执行契约」一节。

## 一、基线测量（优化前）

在任何改动之前先量清楚现状，数字不过夜猜：

| 项 | 基线 | 说明 |
|---|---|---|
| 离线测试 | 86 个，全过，约 0.14s | `python -m unittest discover -s tests`（仓库根目录内跑） |
| SKILL.md | 479 行 | agent 每次触发 skill 至少读它 |
| references/pitfalls.md | 1308 行 | 旧指引写「每次部署都读」，等于每次部署都烧一遍全文上下文 |
| scripts/render_report.py | 868 行 | 全仓最大脚本，字符串模板占比高 |
| scripts/deploy_nodes.py | 727 行 | 建站核心，含多入站 DB 直写兜底 |

两个推论直接决定优化方向：

1. **网络吞吐不是本仓的算力瓶颈**，脚本是部署编排器，不存在「100x faster」的热路径。
   把数量级目标转译到真实的贵资源上：**agent 上下文**与**排障轮次**。
   目标是 happy path 不通读 1308 行坑位文档、故障先走症状表命中章节，
   这是可测量的数量级（全文 → 一节）且不会诱导降低校验精度刷分。
2. **删代码前先看覆盖**：`render_report.py` 的 HTML/MD 渲染只有样例级测试，
   远端 shell 脚本（`setup_base.sh` / `install_sui.sh` / `verify_nodes.sh`）没有离线执行覆盖。
   在这种覆盖下追求行数指标，大概率删掉的是兜底逻辑而非死代码（原版翻车点）。

## 二、历史缺陷聚类 → 性质测试（git log 提炼）

按优化版提示词的做法：只看核心提交，跳过纯文档重排，把单点修复升格为整类性质。
验证手段只用标准库（固定种子随机 + 穷举），不新增依赖——本仓面向任意 VPS
的干净 Python 环境，多一个 `hypothesis` 就会多一处装不上跑不了的断点。

| 历史修复（提交要点） | 缺陷类 | 提炼出的性质 | 落点 |
|---|---|---|---|
| 多入站保存 `malformed JSON`、links 不重建（v1.5.0） | 多入站绑定与分享链接不一致 | 多入站必走「存 1 个 + DB 直写」；重建后链接覆盖全部入站 | `test_sui.py` 既有 + `TestLinkRoundTrip` |
| 空证书误判、测速恒为 0（v1.5.0） | 外部端点上限/无 UA 静默失败 | Cloudflare 测速 URL 字节数恒 < 100,000,000；`_curl` 必带 UA | `TestBenchUrlProperties` + 既有 |
| bench 落盘格式与报告对不齐（6df5354） | 生产者/消费者契约漂移 | `measured.json` 键名与 `load_measured` 预期一致，无数据时整节省略而非报错 | 既有 `TestBenchAndReport` |
| DEAD_PORTS 没进白名单（58dd826） | 配置键只在一处登记 | 脚本读的每个配置键必须在 `load_env` 白名单里 | 既有 `test_all_config_keys_declared` |
| 兼容性表与代码不一致（f6025c5 起） | 文档第二副本漂移 | README **与 SKILL.md 两份**兼容表都与 `CLIENT_SUPPORT` 逐格相等 | `TestDocInvariants`（补上 SKILL 侧） |
| 节点集裁剪（f2c50af、7523cb9） | 可选节点半成品（建了入站没开防火墙等） | 开关 2^3 全组合下：开⇔节点在、关⇔节点不在，tag/TLS/端口命名空间自洽 | `TestNodeSpecProperties` |
| 端口轮换与体检诊断（ee32f63、9daac4f） | 三种不同故障在外部看都是超时 | 诊断矩阵穷举：OPEN 必正常、UDP 永不断言正常/被封、缺监听或缺放行各有其名 | `TestDiagnoseMatrix` |
| Clash 节点数按 `- name:` 数错（e2cd3e8） | 用文本数冒充语义数 | 节点集合以解析结果为准，不以行数计 | 既有（`verify_nodes.sh` 注释 + pitfalls §6.7） |

铁律执行情况：性质测试跑出的每个反例都先修代码再留测试，没有放宽任何一条性质凑绿。

## 三、承重隐式不变量与验证器

普通业务代码没有定理证明器，直接要求「formally prove」只会得到自然语言伪证明。
本仓的替代物是**可执行断言**：每条不变量要么有代码入口校验，要么有测试在 CI 里
对整类输入复验，两者都没有的不变量不许写进交付结论。

| # | 不变量 | 破坏时的症状 | 验证器 |
|---|---|---|---|
| 1 | 已启用节点端口在 1-65535、同传输层不重复（SS 占双栈） | sing-box 核心起不来，报错在日志深处 | `node_specs()` 校验 + `TestNodeSpecValidation` |
| 2 | 默认值/端口池/示例配置永不含 443；显式填 443 是知情覆盖 | 默认部署即被链路干扰，与协议无关地全灭 | `TestCrossModuleInvariants` |
| 3 | 可选节点开⇔入站/TLS/防火墙/客户端键/报告同生同灭 | 订阅里出现死节点或建了节点没开端口 | `TestNodeSpecProperties` + shell 引用测试；§3.11 |
| 4 | 六处节点集与传输层判定一致 | 体检找不到节点、轮换不了、报告列缺失 | `TestCrossModuleInvariants` |
| 5 | `build_link` → `link_params` 往返一致，`mport` 当且仅当给了跳跃范围 | v2rayN 刷不出节点或跳跃不生效 | `TestLinkRoundTrip`；§6.10 |
| 6 | 凭据合并幂等不覆盖；脱敏不改原件不泄密 | 重跑脚本后客户端凭据漂移、脱敏报告外泄 | `TestMergeAndRedactProperties` |
| 7 | TCP OPEN 必判正常；UDP 永不判正常/被封锁 | 把防火墙问题误判成端口被封，白换一轮端口 | `TestDiagnoseMatrix`；§1.5 |
| 8 | 两份兼容表与代码逐格一致、§ 引用不悬空 | 用户按错表选客户端，反复「连不上」 | `TestDocs` + `TestDocInvariants` |
| 9 | 吞吐必须整包（100MB 量级），6 秒窗口结论作废 | 带宽低估 3-4 倍，节点排序得出反结论 | `bench_nodes.py` 默认值 + `TestBenchUrlProperties`；§1.6 |

## 四、本轮用探针搜出的反例与修复（先修代码，不放宽测试）

优化前先写探针在整类输入上搜反例，搜到两处真实的存活不变量缺口：

1. **`node_specs` 静默接受坏端口组合**：`REALITY_PORT=8443` 与默认 AnyTLS 同占 TCP 8443、
   `ANYTLS_PORT=0/-1/65536`、SS 与 TUIC 同号占 UDP，都被原样放行，
   直到 sing-box 因监听冲突起不来才在日志里暴露，根因是 deploy.env 的一个错字。
   修复：`node_specs()` 入口显式校验范围与同传输层唯一（SS 按双栈），
   错误信息指名冲突的两个节点与端口；显式 443 保留为知情覆盖不拦截。
   锁：`TestNodeSpecValidation`（含边界 1 / 65535、非数字键名报错、同号不同传输层合法共存）。
2. **`check_ports.parse_listen` 漏行尾端口**：正则要求端口后跟空白，
   `ss` 输出被截断到行尾时最后一个监听端口被漏掉，体检双向对照会误报「服务未监听」。
   修复：端口后跟空白**或行尾**，同时挡住把 IP 八位组误当端口（其后跟 `.`/`:`）。
   锁：`TestParseListenProperties`。

## 五、删减候选清单（按「省行数 / 破坏风险」排序，本轮只执行第 1 项）

- [x] **SKILL.md 叙述压缩**：443 与 TUIC 两节的实测过程与 pitfalls 全文重复，
      只保留结论、数字与第一动作，细节指针化。信息零丢失（原文在 pitfalls §1 / §6.8 与 README）。
- [ ] **pitfalls.md 通读改按需读**：1308 行不删——它是有症状索引的知识库，
      删的是「每次部署都读」的阅读规则，不是内容。风险最低、上下文收益最大，已在 SKILL 契约中改。
- [ ] **render_report.py 拆分**（868 行）：最大块，但渲染层只有样例测试兜底，
      先补 MD/HTML 全量表征测试（characterization）再谈拆分，本轮不动。
- [ ] **shell 脚本与 Python 的端口逻辑合并**：跨语言重复真实存在，
      但远端执行环境无离线覆盖，合并收益/风险不划算；改为用测试钉住两边引用同一组键。

结论：本轮不追求行数百分比。优化版提示词的正确顺序是先补表征测试兜底、
再分小步删减；跳过第一步的「delete half」删掉的通常是兜底逻辑。

## 六、复现方式

```bash
# 仓库根目录内；不需要 VPS、不需要网络
python -m unittest discover -s tests -v
```

改动验收标准：新增测试全部通过（性质反例修代码而非改测试放行）、
既有 86 个测试不回退、所有 CLI 与 deploy.env 契约不变。
