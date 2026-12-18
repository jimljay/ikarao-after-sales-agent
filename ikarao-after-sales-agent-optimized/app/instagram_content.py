"""Type evidence from Instagram Graph message objects and signed messaging events."""
from collections.abc import Mapping

LABELS = {
    'story_mention': '快拍提及', 'story_reply': '快拍回复',
    'image': '图片附件', 'video': '视频附件', 'audio': '音频附件',
    'file': '文件附件', 'template': '模板卡片', 'share': '分享内容',
    'unsupported': '平台不支持的内容', 'unknown': '消息类型未确认',
}
GRAPH_FIELDS = 'id,created_time,from{id},to{id},message,story,is_unsupported,is_deleted,shares{id,type},attachments{id,mime_type,image_data,video_data,file_url,generic_template}'


def items(value):
    if isinstance(value, Mapping):
        value = value.get('data')
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def kinds(message):
    result = []
    def add(kind):
        if kind not in result:
            result.append(kind)
    story = message.get('story')
    if isinstance(story, Mapping):
        if 'mention' in story:
            add('story_mention')
        if 'reply_to' in story or 'reply' in story:
            add('story_reply')
    reply = message.get('reply_to')
    if isinstance(reply, Mapping) and isinstance(reply.get('story'), Mapping):
        add('story_reply')
    for attachment in items(message.get('attachments')):
        kind = attachment.get('type')
        if kind in ('story_mention', 'image', 'video', 'audio', 'file', 'template'):
            add(kind)
        if kind in ('share', 'ig_reel', 'reel'):
            add('share')
        for key, value in [('image_data','image'), ('video_data','video'), ('audio_data','audio'),
                           ('generic_template','template')]:
            if attachment.get(key):
                add(value)
        mime = str(attachment.get('mime_type') or '').partition('/')[0]
        if mime in ('image','video','audio'):
            add(mime)
        if attachment.get('file_url') and not (mime in ('image','video','audio') or
                attachment.get('image_data') or attachment.get('video_data')):
            add('file')
    if items(message.get('shares')):
        add('share')
    if message.get('is_unsupported') is True:
        add('unsupported')
    return result


def label(kinds):
    return '、'.join(LABELS[k] for k in kinds if k in LABELS)
