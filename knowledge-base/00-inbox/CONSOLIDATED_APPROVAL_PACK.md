# 知识卡集中审批总单

正式生效 ready **39** ｜ 待审批 **1** ｜ 🔴 红灯 **1** ｜ 🟡 黄灯 **0**

全库校验 通过 ｜ 32 条护栏回归 32/32 通过

按实际最高风险分区。摘要供复核，勾选不会改变卡片状态，重新生成会覆盖本单。

## 🔴 红灯待审区（高风险） · 1

### 跨来源规格差异与客服待审口径

- card_id `products-cross-source-spec-discrepancies` · [原卡](../01-products/revisions-sn/cross-source-spec-discrepancies.md) · `01-products/revisions-sn/cross-source-spec-discrepancies.md`
- 机型 Break X1、Break X2、Shell S1、Shell S2、Shell S3 ｜ 渠道 ALL
- source_id official-manuals-pdf, official-products-catalog, official-support-v4-guided
- 自动定档 声明 yellow，风险词 warrant
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **已由产品部定标**
  - 对客答复功率统一采用官网宣传的峰值功率（Peak Power），Break X1 460W、Break X2 300W、Shell S1 280W、Shell S2 140W、Shell S3 80W。仅在客户专门追问说明书细项时解释，分路功率或额定功率与峰值功率属于不同物理指标，并非参数冲突。不得将峰值当作持续输出或自行换算 RMS。
- **官网待补与待核实事项**
  - 以下四项待审。先核对订单 SKU、机身型号和说明书版本。
  - 核对项 · 来源差异或缺口 · 建议答复与人工定标
  - Shell S1 随箱麦 · 导购概览 1 支，蓝色和金色商品标题均写 2 支自充电无线麦，另有 4 麦套装。 · 请提供下单页和到货合照。按 SKU 核对外箱、分箱与独立配件包，再判定缺件。请销售确认各套装清单。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

## 🟡 黄灯待审区（中风险） · 0

## 批量批准

仅替换为人工已确认通过的 ID 和审核人，在仓库根目录执行。

```sh
/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve-ids CARD_ID_1,CARD_ID_2 --reviewer "姓名"
```
