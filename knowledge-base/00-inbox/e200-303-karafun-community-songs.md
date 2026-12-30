---
status: pending_rd_confirmation
target_card: "03-apps-and-services/known-software-regressions-hotlist.md"
planned_aliases_en: ["E200-303", "community songs error", "blue icon karafun"]
---

# KaraFun Community Songs（蓝色图标）报错 E200-303

仅供暂存与研发复核（staging-only），不进入 `kb_index.json`。研发确认前不得写入 ready 卡或作为对客处理承诺。

## 证据

6 个独立客户线程（匿名 ID）：

- `1a0b4b7c127a72f4`
- `1a102a542ad99c59`
- `1a16adae7bf69951`
- `1a17695dd0243e9a`
- `1a1cc6818093e941`
- `1a1cca5f4502c91b`

闭环线程 `1a1cca5f4502c91b` 中，技术团队远端推包后，客户当天确认恢复。该个案无法证明所有机型和版本都适用，也不能据此承诺修复时效。

## Release Gate（待研发一句话确认）

KaraFun 社区歌曲（蓝色图标 Community Songs）报错 `E200-303` 是否已彻底合入当前最新公版 OTA（客户直接 `Settings > About > Check for Updates` 即可修复），还是仍需客服首轮收齐 SN + 报错照片交技术定向远程推送修复版？

- 若最新公版 OTA 已合入 → 转正写入 `known-software-regressions-hotlist.md`：优先引导 `Settings > About > Check for Updates` 升级并复测社区歌曲；
- 若仍需定向推包 → 转正写入 `known-software-regressions-hotlist.md`：非硬件/网络故障，勿让客户反复重装或退机，首轮一次收齐 SN + 报错照片交技术远程推送修复版。
