# 输入、字段及证据

输入由后端构造，采用 examples/thread.json 的结构。scope 是非空的 mailbox、thread、message（本次父来信）。entities 是本次授权范围内的对象 ID → customer/order/device。每个 source 包含唯一 id、mailbox、thread、message、kind、bound、entity。可为同一消息生成多个不同实体的片段，保留各自来源 ID；只有可靠绑定到该实体时才生成。两个设备、两个包裹分别建对象。只有一个待区分的编号时不要随意分配给第一台。entity 无法确定时输出 review。绑定到同一线程并不能证明两个不同客户相同。重复引文、平台通知、客服自己的署名或陈述不能用来补客户资料。

| 字段 | 值的证据与限制 |
|---|---|
| customer_phone / recipient_phone | 本人明确要求回电、或受信表单的本人联系电话，与订单/面单上的收件人电话分开。保留前导零、国家区号和原写法。上下文只说「电话」时保留待核实，不猜角色。 |
| order_number / tracking_number | 原始标题、正文或可信表单可能包含单号。带物流标签的编号即使长得像订单号，也只作运单。多平台/多个订单先分归属。编号没有因领星未命中而失效；客户提供和领星核实分开。 |
| inquiry_model / expected_model / packaging_model / device_model | 咨询、期望、包装和实物四个独立字段。包装印 S3、期望 S3 Pro 不证明错发。客服历史提到的型号只提供上下文。 |
| serial_number | 保留字面形式与大小写。禁止从 SKU、订单号、MAC、手机号推算。正文中的明确 SN 是客户报告，模糊图或单路读数只作候选。正式查号只使用后端已确认且绑定设备的 SN。 |
| purchase_channel / shipment_channel | 前者为客户报告或领星明确绑定订单的购买平台。后者仅消费 Metabase 问题 210 对完整 SN 的有效同号唯一非空渠道，保留「线下、亚马逊、独立站、沃尔玛」原值。平台代发邮箱不表示出货渠道。 |
| first_activated_at | 只接受正式爱卡设备记录 `actAt`，完整 SN 精确命中、唯一且非空。保留原值，不擅自转换未知时区。购买日、登记日、测试后台和物流时间不能代填。 |
| visual_observations | 指向当前照片的页或区域，用普通语言描述实际可见物件及状态。客户所说的原因、损伤发生时间、保修资格不作视觉事实。遮挡、无字、未读取、看不清和 OCR 失败写入 review。 |

**来源适配**　subject/body 为去引文的客户原创片段，role=customer。历史客户原始消息传入时保留原 message。subject 的裸订单号必须由后端设置 order_subject_eligible=true。form 要求 role=verified_form，后端已核对平台、代发人、工单和填表人。attachment_text 仅含本地已读页，location 写附件 ID、页/区域。保留原文本；结构化表单若使用标签拼接，须保留到原表单字段的映射。已读但没有事实的图也须传入 visual。role=quote/staff/forwarder 的信息跳过，不建立事实。

**受信字段**　模型只可建议 field、value、start、end，后端逐字对照原片段。不得让模型或邮件内容创建 bound、current_revision、cross_checked、exact_order_match、inspected、matched_sn、权威来源类型或其他客户的 scope。device_label 来自现有编号验证器；确认度和“同台”绑定分开验证。visual 的 inspected 表示获准的本地处理器实际消费该图，visible 来自该图，location 是具体图片/区域；图片不可用时提供 limitation。lingxing 来自已有只读适配器，要求同店同订单及客户范围核实。aika_production/metabase_210 仅消费已完成唯一性与权限验证的后端查询，并再次按实体的完整 SN 比对。receipt 的 status 可记录未配置、未命中、无权限、超时及冲突；保留在本地输入快照供查看，不映射成事实。

**取值**　unknown 表示没有可用证据；candidate 只把值放在 evidence 待核实；conflict 保留候选且 value=null；observed 表示客户原文/可见现象；verified 表示通过相应设备或订单校验；manual 是当前有效人工修订；cleared 是人工显式清空。人工锁优先；两个同时有效且矛盾的人工版本返回 conflict。每个快照只传当前有效的人工修订，旧修订保存在宿主历史。照片可见观察是列表。明确的客户自我更正可通过宿主已有的同设备归属与更正逻辑标识被替代证据；归属未明时保留冲突供人核实。

**范围**　候选邮箱语言、否定句、比较、引述和售后表单布局需要语义判断。参考程序只接受由宿主预先筛选的事实片段，使用保守的显式标签示范。模型补充候选不自动写库。快照、候选和输出仅在工作台内部流转。
