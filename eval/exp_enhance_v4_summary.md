# 经验增强受控实验 v4 汇总（dev + locked_test）

生成日期：2026-12-22  
完整结论与口径：[docs/项目二_经验增强受控实验_v4结果_20261222.md](../docs/项目二_经验增强受控实验_v4结果_20261222.md)  
预注册：[docs/项目二_经验增强受控实验_v4预注册与口径_20261222.md](../docs/项目二_经验增强受控实验_v4预注册与口径_20261222.md)

- dev：`eval/exp_enhance_v4_dev/`（240 行 metrics；run 20261222-153806）
- locked_test（复用，仅最终一次）：`eval/exp_enhance_v4_locked/`（240 行 metrics；run 20261222-155117）
- 模型：`deepseek-v4.1-flash`，temperature=0.2，max_tokens=8000；单轮/两段式，候选证据包给定；非旧 60×2 工具循环、非在线流量。

## 主表（合并 dev+locked，n=120，探索性合并）

| arm | traceable 主因命中 | label-only | witness 覆盖 | 引用全部有效 |
|---|---:|---:|---:|---:|
| cold_start | 65/120 = 54.2% | 101/120 = 84.2% | 66/120 = 55.0% | 113/120 = 94.2% |
| experience_cards | **88/120 = 73.3%** | 103/120 = 85.8% | **88/120 = 73.3%** | 112/120 = 93.3% |
| experience_verified | **93/120 = 77.5%** | 96/120 = 80.0% | **94/120 = 78.3%** | 111/120 = 92.5% |
| static_reference | 79/120 = 65.8% | 103/120 = 85.8% | 79/120 = 65.8% | 99/120 = 82.5% |

精确 McNemar 双侧（vs cold_start）：cards traceable +19.2pp p=0.0011；verified traceable +23.3pp p=0.0003；cards label +1.7pp p=0.7905；verified label −4.2pp p=0.4244；static 引用有效 −11.7pp p=0.0094。

## 各 split

| split | arm | traceable | label-only | witness |
|---|---|---:|---:|---:|
| dev (n=60) | cold_start | 30/60=50.0% | 50/60=83.3% | 31/60=51.7% |
| dev | experience_cards | 44/60=73.3%（+23.3pp, p=.0066） | 53/60=88.3% | 44/60=73.3% |
| dev | experience_verified | 46/60=76.7%（+26.7pp, p=.0070） | 47/60=78.3% | 47/60=78.3% |
| locked | cold_start | 35/60=58.3% | 51/60=85.0% | 35/60=58.3% |
| locked | experience_cards | 44/60=73.3%（+15.0pp, p=.0931） | 50/60=83.3% | 44/60=73.3% |
| locked | experience_verified | 47/60=78.3%（+20.0pp, p=.0290） | 49/60=81.7% | 47/60=78.3% |

## 分层（合并，探索性）

- **单因 n=60**：traceable cold 36/60=60.0% → cards 51/60=85.0%（p=.0007）→ verified **58/60=96.7%**（p≈3e-6；dev 29/30、locked 29/30）；label cold 52/60=86.7% → cards 57/60=95.0% → verified 58/60=96.7%。
- **双因 n=60**：traceable cold 29/60=48.3% → cards 37/60=61.7%（**+13.3pp**；dev 14→18/30、locked 15→19/30，两个 split 都是 +4 题、均 +13.3pp；gains/losses=18/10，p=.185，未达显著）→ verified 35/60=58.3%；label cold 49/60=81.7% → cards 46/60=76.7%（−5pp, n.s.）→ verified **38/60=63.3%（−18.3pp, p=.0127）**。双因可写“难例方向性正向改善（+13.3pp）、四臂中经验卡可追溯最高（61.7%）、仍是最难部分”；不要写“显著/已攻克”，也不要用 verified 当双因默认。

## 成本

合并 480 次调用约 2.73M tokens。单题平均总 tokens：cold ~3.6k、cards ~7.0k、verified ~7.9k（额外一次计数 call，延迟 ~22s）、static ~4.3k。

## 要点

1. 冷启动 **label 84.2%** 已经不错；真正短板是**可追溯证据**（traceable 54.2%、witness 55.0%）。
2. 经验卡 playbook 显著提升 **traceable/witness**，label 基本持平；**不是**整体 label 准确率大幅提升。
3. **单因** 经验卡+核验达到 **96.7% 可追溯**（dev/locked 均 29/30）；**双因**仍难，核验 arm 双因 label 明显下降。
4. 静态完整目录不如经验卡（traceable 65.8% vs 73.3%），且引用有效率显著下降（82.5% vs 94.2%）；经验卡并非“多喂机制说明”的同义词。
5. locked 为复用验证集；dev+locked 合并为探索性汇总；不写“自进化/在线流量”。
6. **verified arm 稳定性**：两段式 count 调用空响应 dev 2/60、locked 6/60（无重试，直接按首项兜底），故其整体 label/traceable 受损；cards arm 两 split 0 invalid/0 error。verified 只适合作为“单因强化 96.7%”的探索性结果，不宜默认用于双因。
