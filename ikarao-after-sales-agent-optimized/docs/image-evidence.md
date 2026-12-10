# 客户图片证据（1.7.9 本地候选）

## 运行条件

沿用 requirements.txt 中的 Pillow 与 zxing-cpp。OCR 可用 Tesseract，按 OCR_LANGUAGES 加载已安装语言包（默认 eng+chi_sim）。macOS 没安装 Tesseract 时用本机 Swift 和 Apple Vision。Apple Vision 在此处只负责 OCR。未安装引擎或图片损坏时给出人工核对状态。

整图分析需要已有的 LLM_PROVIDER、LLM_MODEL 和相应凭据支持图片输入，且 LLM_SUPPORTS_VISION=true、适配器 supports_images 为真。关闭可设 LLM_SUPPORTS_VISION=false。仅更改这个标志不会给文本模型增加视觉能力。没有第二套服务地址、租户或密钥，也不会探测新平台。开启意味着通过筛查的图片会在本机去除元数据、缩放重编码后传给该既有服务。实网启用前需核实该模型的多模态能力及图片处理授权。

## 处理边界

- 工作台按已登录邮箱、线程、客户消息和附件序号关联。保留有文件名的旧索引，未命名的内嵌图附加在其后。沿用单件 20 MiB、单轮 20 件和合计 40 MiB 限制，超限交人工。图片上限 3000 万像素。动画不作为单一现场照片交给视觉模型。
- 本地 OCR 和条码先行。敏感信息、指令、条码冲突或 OCR 失败会阻止整图提交。二次处理不落库原始图片识别全文，业务证据只保留允许的字段。此逻辑不删除原邮件、原有附件缓存或历史记录。OCR 筛查无法保证检出所有敏感像素或遮挡内容。请勿将其当作全图匿名化工具。
- 每张可用图片独立分类，模型不能调用工具。只能使用限定的可见现象、配件及物流描述。视觉单独返回的型号、版本、编号等仅作候选，不自动修正 OCR。客户提供的订单及物流截图不能证明现在的状态、权益或处理结果。图片无文字且未启用视觉时不声称读懂画面。仅把明确标为客户本人的电话用于会话资料，图片电话不进入回复模型。
- 可靠证据、候选、冲突分别保存。标识符保留原大小写。相互矛盾的完整号码交人工处理。既有手动更正和清空优先。多张图片中，不根据同一客户就认定任意两项属于同一设备。仅在相关来信中提取起草证据。草稿的 used_facts 表示生成时放入上下文的事实，不表示模型引用了具体句子。重试和迟到结果不会覆盖原稿。
- 整图分析每轮并发最多 3，每图模型调用上限 10 秒，整轮视觉阶段上限 24 秒。起草等待图片流程最多 28 秒，关闭视觉时为 8 秒，超时使用当时已经读取的材料。图片内容散列和模型配置共同决定缓存键，邮箱隔离，视觉结果有效期 30 天，失败退避 90 秒，单邮箱可重算视觉缓存最多 1024 条。单图内容匹配去重不复用消息归属，原始来源和生成快照单独记录。
- 手机拍照倾斜、低光、错别字、复杂多列表格及没有清晰文字或标签的图片仍可能无法识别。不能从静态图推断断音、发热原因、实际故障根因、硬件代际、平台或价格政策。识别失败时保留原文和人工处理入口。

## 合成回归

在应用根目录、隔离 Python 环境中执行，使用临时 SQLite、合成 PNG、内存 Gmail 和模拟模型。无需客户数据或外部服务。

```sh
PYTHONPATH=.:tests python -m unittest test_image_evidence test_photo_serial test_sn_device test_document_reading test_independent_partial_attachments
RUN_NATIVE_SN_OCR=1 PYTHONPATH=.:tests python -m unittest test_photo_serial.SerialPhoto.test_real_png_to_profile
```

第二条需要本机可用的 OCR 引擎。它验证 PNG 到会话资料的链路。第一条内的整图分类测试验证接口和处理约束，不是线上视觉模型准确率评测。

### About 照片的离线发布验收

在发布用 Linux 镜像内安装现有生产 OCR 依赖，挂载当前版本的合成测试，禁用网络，在可写的临时目录运行以下命令。第一步经过真实 Tesseract 子进程、历史失败记录、资料接口及持久化重开，生成仅含合成资料的 JSON。普通 Python 全量套件也会发现对应的后端测试。在有 Chrome 或 Playwright Chromium 的隔离环境运行第二步，检查同一份资料是否实际进入设备与 SN 栏，以及晚到结果是否保留手写正文。

```sh
PYTHONPATH=.:tests python tests/about_ocr_release_checks.py --export-profile /tmp/about-profile.json
PYTHONPATH=.:tests python tests/about_ocr_release_checks.py --profile-json /tmp/about-profile.json --output /tmp/about-ui
```

两步均通过才记为此链路发布验收通过。若开发机没有 Tesseract，使用候选镜像生成第一步的结果。
