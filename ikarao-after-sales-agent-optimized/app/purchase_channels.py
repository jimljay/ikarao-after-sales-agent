"""Business categories for purchase evidence; retain original values in their source records."""

OPTIONS = ('Amazon', 'Shopify', 'Walmart', '线下')
ALIASES = {
    'amazon':'Amazon', '亚马逊':'Amazon',
    'shopify':'Shopify', '独立站':'Shopify', '官网':'Shopify', '官方独立站':'Shopify',
    'official website':'Shopify', 'ikarao store':'Shopify', 'ikarao.com':'Shopify',
    'ikarao website':'Shopify', 'ikarao official website':'Shopify',
    'walmart':'Walmart', '沃尔玛':'Walmart', '线下':'线下', 'offline':'线下',
    'physical store':'线下', 'physical retail store':'线下', '实体店':'线下',
}


def categories(*values):
    labels = {}
    for value in values:
        for part in (value or '').split('、'):
            label = ALIASES.get(' '.join(part.casefold().split()))
            if label:
                labels[label] = None
    return '、'.join(labels)


def valid_edit(value):
    return value == '' or all(part in OPTIONS for part in value.split('、'))


def _norm_order(val):
    return (val or '').strip().casefold()


def project(summary, sources, ambiguous, candidates, inquiry, view):
    """Combine only evidence for this conversation and order. Preserve the underlying statements."""
    source = sources.get('channel', {})
    original = summary.get('channel', '')
    if source.get('method') == 'manual' and not original:
        return
    order = _norm_order(summary.get('order_number'))
    if original and source.get('method') != 'manual':
        source_order = _norm_order(source.get('purchase_order'))
        if source_order and source_order != order:
            original, source = '', {}
    ocr_channel = bool(original) and source.get('method') == 'attachment_ocr'
    rows = [c for c in candidates if c.get('field')=='channel' and categories(c.get('value'))
            and c.get('thread_id')==view['thread_id'] and not c.get('review_only')]
    images = None
    if view.get('attachment_readings') and (
            'channel' in ambiguous or ocr_channel or any(c.get('method') == 'attachment_ocr' for c in rows)):
        from app.image_evidence import for_inquiry
        images = for_inquiry(view, inquiry)
        mismatches = [f for f in images['facts']
                      if f['field'] == 'order_number' and _norm_order(f['value']) != order]
        mismatched_attachments = {(f['message_id'], f['index']) for f in mismatches}
        # Older profile evidence identifies attachments by filename only.
        image_filenames = {(img.get('message_id'), img.get('index')): img.get('filename')
                           for img in images.get('images', []) if img.get('filename')}
        mismatched_filenames = set()
        for f in mismatches:
            filename = f.get('filename') or image_filenames.get((f['message_id'], f['index']))
            if filename:
                mismatched_filenames.add((f['message_id'], filename))

        def mismatched_ocr(candidate, index):
            if candidate.get('method') != 'attachment_ocr':
                return False
            mid = candidate.get('message_id')
            return ((mid, index) in mismatched_attachments or
                    (index is None and (mid, candidate.get('attachment')) in mismatched_filenames))

        if ocr_channel and mismatched_ocr(source, source.get('index', source.get('attachment_index'))):
            original, source = '', {}
        rows = [c for c in rows if not mismatched_ocr(c, c.get('attachment_index'))]
    current = inquiry.get('latest_message_id')
    distinct_orders = {_norm_order(c['value']) for c in candidates if c.get('field')=='order_number'}
    image_conflict = False
    if 'channel' in ambiguous and images:
        image_conflict = any(f['field'] in {'channel','order_number','product'}
                             for f in images['conflicts']) or any(
            f['field']=='channel' for f in images['facts'])
    if (image_conflict or len(inquiry.get('models',[]))>1 or inquiry.get('sn_conflict')
            or 'order_number' in ambiguous or len(distinct_orders)>1):
        rows = []
    else:
        rows = [c for c in rows if (order and _norm_order(c.get('purchase_order')) == order)
                or (current and c.get('message_id')==current and not c.get('purchase_order'))]
    mapped = categories(original, *(row['value'] for row in rows))
    if mapped:
        summary['channel'] = mapped
        sources['channel'] = {**(source or rows[0]), 'raw_value':source.get('raw_value', original),
                              'channel_evidence':list(rows)}
        if 'channel' in ambiguous:
            ambiguous.remove('channel')
    else:
        summary.pop('channel',None)
        if sources.get('channel', {}).get('method') != 'manual':
            sources.pop('channel', None)
