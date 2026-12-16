---
id: "templates-and-tone-multilingual-10lang-fixed-replies"
title: "十语种收件、SN 照片、感谢与安全退运固定回复"
domain: "06-templates-and-tone"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
source_ref: ["../ikarao-after-sales-agent-optimized/app/quick_reply.py", "../ikarao-after-sales-agent-optimized/app/turn_priority.py", "../ikarao-after-sales-agent-optimized/app/reply_quality.py"]
updated_at: "2026-12-16"
---

# 十语种收件、SN 照片、感谢与安全退运固定回复

按客户当前使用的语言选择对应原文。先核对最新诉求与未结风险，固定文本只覆盖下列场景。

- RECEIVED 仅确认收件，不能代替实质答复或作为合格解决方案。
- SERIAL_PHOTO_ACK 用于已收到待核的 SN 照片，不能据此认定序列号已识别或保修已通过。
- THANKS_REPLIES 仅用于纯感谢，无其他诉求或待办。
- RETURN_HOLD 用于既往安全事件后准备退运，先暂停包装、移动和交寄，待人工确认安全方式。当前仍有危险时优先急停与应急处置。

## 草稿质量的五类红线

1. 通用机器占位语（generic_machine_placeholder）不能当正式处理答复。
2. 过短、残缺或只剩签名（draft_incomplete_or_signature_only）。允许符合条件的简短致谢及完整中日韩句子。
3. 西文客户稿混入内部中文（internal_chinese_in_customer_reply）。
4. 客户稿泄露内部备注（internal_note_in_customer_reply）。
5. 生成正文与目标语言不符或无法确认（reply_language_unverified）。结构检查通过仍须复核目标语言、事实、承诺和收件人。

## en 英语

**RECEIVED**

Thank you for your message. We've received your question and will check the details before advising you on the next step.

**SERIAL_PHOTO_ACK**

Thanks for sending the serial-number photo. We’ll review it alongside the issue you described.

**THANKS_REPLIES**

You're very welcome! We're glad we could help.

**RETURN_HOLD**

Please wait before packing, moving or dropping off the device. Because of the earlier safety issue, we need to verify the safe return method, the return label and designated carrier before confirming where you can take it.

## zh 中文

**RECEIVED**

您好，已收到您的来信。谢谢您联系我们，我们会核对您提到的情况，再向您说明下一步可以怎么处理。

**SERIAL_PHOTO_ACK**

谢谢您补发序列号照片。我们会结合您之前描述的问题核对这张照片。

**THANKS_REPLIES**

不客气！很高兴能帮到您。

**RETURN_HOLD**

请先暂缓装箱、搬运或到店投递。考虑到设备此前出现的安全问题，我们需要先人工核实安全退运方式、预付面单及指定承运商，再确认是否可以到店投递。

## de 德语

**RECEIVED**

Vielen Dank für Ihre Nachricht. Wir prüfen Ihre Angaben und melden uns mit dem nächsten Schritt bei Ihnen.

**SERIAL_PHOTO_ACK**

Danke für das Foto der Seriennummer. Wir prüfen es zusammen mit dem von Ihnen beschriebenen Problem.

**THANKS_REPLIES**

Sehr gerne! Wir freuen uns, dass wir helfen konnten.

**RETURN_HOLD**

Bitte warten Sie mit dem Verpacken, Bewegen oder Abgeben des Geräts. Wegen des früheren Sicherheitsproblems müssen wir zuerst den sicheren Rückgabeweg, das Rücksendeetikett und den zuständigen Versanddienst prüfen.

## fr 法语

**RECEIVED**

Merci pour votre message. Nous allons vérifier les éléments que vous nous avez transmis avant de vous indiquer la prochaine étape.

**SERIAL_PHOTO_ACK**

Merci pour la photo du numéro de série. Nous allons l’examiner en tenant compte du problème que vous avez décrit.

**THANKS_REPLIES**

Avec plaisir ! Nous sommes heureux d’avoir pu vous aider.

**RETURN_HOLD**

Merci de patienter avant d’emballer, de déplacer ou de déposer l’appareil. À la suite du problème de sécurité signalé, nous devons vérifier les conditions de retour, l’étiquette prépayée et le transporteur avant de confirmer le lieu de dépôt.

## es 西班牙语

**RECEIVED**

Gracias por su mensaje. Revisaremos los detalles que nos ha enviado para indicarle el siguiente paso.

**SERIAL_PHOTO_ACK**

Gracias por la foto del número de serie. La revisaremos junto con el problema que nos describió.

**THANKS_REPLIES**

¡De nada! Nos alegra haber podido ayudarte.

**RETURN_HOLD**

Por favor, espere antes de embalar, mover o entregar el equipo. Debido al problema de seguridad anterior, debemos verificar el método de devolución, la etiqueta prepagada y el transportista antes de confirmar el punto de entrega.

## it 意大利语

**RECEIVED**

Grazie per il messaggio. Verificheremo le informazioni che ci ha inviato prima di indicarle il prossimo passo.

**SERIAL_PHOTO_ACK**

Grazie per la foto del numero di serie. La esamineremo tenendo conto del problema che ci ha descritto.

**THANKS_REPLIES**

Prego! Siamo felici di essere stati utili.

**RETURN_HOLD**

La preghiamo di attendere prima di imballare, spostare o consegnare il dispositivo. A causa del problema di sicurezza segnalato dobbiamo verificare la modalità di reso, l’etichetta prepagata e il corriere prima di confermare il punto di consegna.

## pt 葡萄牙语

**RECEIVED**

Obrigado pela mensagem. Vamos verificar os detalhes que nos enviou para indicar o próximo passo.

**SERIAL_PHOTO_ACK**

Obrigado pela foto do número de série. Vamos analisá-la juntamente com o problema que descreveu.

**THANKS_REPLIES**

De nada! Ficamos felizes em poder ajudar.

**RETURN_HOLD**

Aguarde antes de embalar, mover ou entregar o aparelho. Devido ao problema de segurança relatado, precisamos verificar o método de devolução, a etiqueta pré-paga e a transportadora antes de confirmar o local de entrega.

## nl 荷兰语

**RECEIVED**

Bedankt voor uw bericht. We bekijken de informatie die u hebt gedeeld en laten u weten wat de volgende stap is.

**SERIAL_PHOTO_ACK**

Bedankt voor de foto van het serienummer. We bekijken die samen met het probleem dat u beschreef.

**THANKS_REPLIES**

Graag gedaan! Fijn dat we konden helpen.

**RETURN_HOLD**

Wacht alstublieft met het inpakken, verplaatsen of afgeven van het apparaat. Vanwege het eerdere veiligheidsprobleem moeten we eerst de veilige retourmethode, het retourlabel en de vervoerder controleren voordat we het afgiftepunt kunnen bevestigen.

## ja 日语

**RECEIVED**

お問い合わせありがとうございます。いただいた内容を確認のうえ、次の対応についてご案内いたします。

**SERIAL_PHOTO_ACK**

シリアル番号の写真をお送りいただきありがとうございます。先ほどお知らせいただいた症状と併せて確認いたします。

**THANKS_REPLIES**

どういたしまして！お役に立ててうれしいです。

**RETURN_HOLD**

梱包や移動、店舗への持ち込みはお待ちください。以前に安全上の問題が報告されているため、安全な返送方法と返送ラベル、指定の配送業者を確認してから持ち込み先をご案内します。

## ko 韩语

**RECEIVED**

문의해 주셔서 감사합니다. 보내 주신 내용을 확인한 뒤 다음 단계를 안내해 드리겠습니다.

**SERIAL_PHOTO_ACK**

일련번호 사진을 보내 주셔서 감사합니다. 말씀해 주신 문제와 함께 확인하겠습니다.

**THANKS_REPLIES**

천만에요! 도움이 되어 기쁩니다.

**RETURN_HOLD**

제품을 포장하거나 이동하거나 접수처에 가져가기 전에 기다려 주세요. 이전에 보고된 안전 문제로 인해 안전한 반송 방법과 반송 라벨 및 지정 운송업체를 먼저 확인해야 합니다.
